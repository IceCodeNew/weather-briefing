from __future__ import annotations

import base64
import binascii
import logging
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from math import isfinite
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeGuard

import httpx
import jwt
import pendulum

from .api_client import api_call_extensions
from .i18n import localization_table, localized_labels, match_language
from .models import (
    LOCAL_WEATHER_CAPABILITY_PROVIDERS,
    AirQualitySnapshot,
    AirQualityTimeKind,
    AllergenLevel,
    AllergenSnapshot,
    ResolvedLocation,
    SourceDocument,
    WeatherContextSnapshot,
    WeatherProviderName,
    normalize_jma_office_code,
)
from .time_utils import datetime_timezone_specifier, parse_datetime_with_default_timezone

if TYPE_CHECKING:
    from collections.abc import Callable

_LOGGER = logging.getLogger("weather_briefing.weather_context")
_ROOT_LOGGER = logging.getLogger("weather_briefing")
_WEATHER_DOC_LABELS = localization_table("weather_document")
_AQ_LABELS = localization_table("air_quality")
_ALLERGEN_LABELS = localization_table("allergen")
_QWEATHER_FORMATS = localization_table("qweather")

OPEN_METEO_WEATHER_BASE_URL = "https://api.open-meteo.com"
OPEN_METEO_AIR_QUALITY_BASE_URL = "https://air-quality-api.open-meteo.com"
AQICN_BASE_URL = "https://api.waqi.info"
JMA_FORECAST_BASE_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast"
NEA_BASE_URL = "https://api-open.data.gov.sg"

_DEFAULT_WEATHER_PROVIDERS: dict[str, tuple[str, ...]] = {
    "mainland_china": (WeatherProviderName.QWEATHER, WeatherProviderName.OPEN_METEO),
    "SG": (WeatherProviderName.OPEN_METEO, WeatherProviderName.NEA_SINGAPORE),
    "JP": (WeatherProviderName.OPEN_METEO, WeatherProviderName.JMA_JAPAN),
    "other": (WeatherProviderName.OPEN_METEO,),
}
_QWEATHER_LANGS = {"zh-CN": "zh", "zh-TW": "zh-hant", "en": "en", "ja": "ja"}
_DEFAULT_INDEX_TYPES = ("1", "3", "6", "7", "8", "15")
_REQUIRED_QW_DAILY = (
    "fxDate",
    "textDay",
    "textNight",
    "tempMin",
    "tempMax",
    "windDirDay",
    "windScaleDay",
    "humidity",
    "precip",
)
_OPEN_METEO_DAILY = (
    "weather_code,temperature_2m_max,temperature_2m_min,apparent_temperature_max,apparent_temperature_min,"
    "precipitation_sum,precipitation_probability_max,wind_speed_10m_max,wind_gusts_10m_max,"
    "wind_direction_10m_dominant,uv_index_max"
)
_WMO_CODES = {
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
POLLEN_TYPES = (
    ("alder", "Alder"),
    ("birch", "Birch"),
    ("grass", "Grass"),
    ("mugwort", "Mugwort"),
    ("olive", "Olive"),
    ("ragweed", "Ragweed"),
)
_AQI_BANDS: tuple[tuple[float | None, str, str], ...] = (
    (50, "Good", "Air pollution risk is low; no activity changes are generally needed."),
    (100, "Moderate", "Unusually sensitive people should consider reducing prolonged or heavy outdoor exertion."),
    (
        150,
        "Unhealthy for sensitive groups",
        "Children, active adults, and people with respiratory disease should reduce prolonged outdoor exertion.",
    ),
    (200, "Unhealthy", "Sensitive groups should avoid prolonged outdoor exertion; everyone else should reduce it."),
    (
        300,
        "Very unhealthy",
        "Everyone should reduce outdoor activity, and sensitive groups should avoid going outdoors.",
    ),
    (None, "Hazardous", "Everyone should avoid outdoor activity and follow local public health advice."),
)
_ALLERGEN_BANDS: tuple[tuple[float | None, str, str], ...] = (
    (0, "None", "Pollen concentrations are negligible; no activity changes are generally needed."),
    (10, "Low", "Pollen concentrations are low; highly sensitive people may take routine precautions."),
    (
        30,
        "Moderate",
        "Pollen concentrations are moderate; sensitive people should wash their face and nose after outdoor activity.",
    ),
    (
        100,
        "High",
        (
            "Pollen concentrations are high; people with pollen allergies should limit outdoor activity "
            "and wear a mask outside."
        ),
    ),
    (
        None,
        "Very high",
        (
            "Pollen concentrations are very high; people with pollen allergies should avoid going outside, "
            "close windows, and use air filtration."
        ),
    ),
)


class WeatherContextError(RuntimeError):
    pass


class UnsupportedForecastDateError(WeatherContextError):
    pass


class AirQualityError(RuntimeError):
    pass


class _RespError(ValueError):
    pass


class WeatherContextProvider(Protocol):
    async def fetch(
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> WeatherContextSnapshot: ...


def _fail(msg: str) -> NoReturn:
    raise WeatherContextError(msg)


def _resp_fail(msg: str) -> NoReturn:
    raise _RespError(msg)


def _val_fail(msg: str) -> NoReturn:
    raise ValueError(msg)


def validate_weather_provider_order(providers: tuple[str, ...]) -> None:
    seen_local = False
    for provider in providers:
        if provider in LOCAL_WEATHER_CAPABILITY_PROVIDERS:
            seen_local = True
        elif seen_local:
            _val_fail("WEATHER_PROVIDERS must place local capability providers after all primary providers")


def weather_providers_for(location: ResolvedLocation, configured: tuple[str, ...] | None) -> tuple[str, ...]:
    if configured is not None:
        validate_weather_provider_order(configured)
        if location.country_code != "SG" and WeatherProviderName.NEA_SINGAPORE in configured:
            available = tuple(p for p in configured if p != WeatherProviderName.NEA_SINGAPORE)
            return available or _val_fail("nea-sg is only available for locations identified as Singapore")
        return configured
    if location.is_mainland_china:
        region = "mainland_china"
    elif location.country_code in {"SG", "JP"}:
        region = location.country_code
    elif location.country_code is None and location.jma_office_code is not None:
        region = "JP"
    else:
        region = "other"
    providers = _DEFAULT_WEATHER_PROVIDERS[region]
    if region == "JP" and location.jma_office_code is None:
        return tuple(p for p in providers if p != WeatherProviderName.JMA_JAPAN)
    return providers


def _band_lookup(value: float, bands: tuple[tuple[float | None, str, str], ...]) -> tuple[str, str]:
    for maximum, category, guidance in bands:
        if maximum is None or value <= maximum:
            return category, guidance
    return bands[-1][1], bands[-1][2]  # pragma: no cover - unbounded final band


def health_guidance(aqi: int) -> tuple[str, str]:
    return _band_lookup(aqi, _AQI_BANDS)


def allergen_guidance(concentration: float) -> tuple[str, str]:
    if not isfinite(concentration) or concentration < 0:
        _val_fail("Pollen concentration must be finite and non-negative")
    return _band_lookup(concentration, _ALLERGEN_BANDS)


def _safe_provider_error(exc: Exception) -> str:
    return f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__


def _float_value(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        msg = "value must be numeric"
        raise TypeError(msg)
    try:
        number = float(value)
    except OverflowError as exc:
        msg = "value must be finite"
        raise ValueError(msg) from exc
    if not isfinite(number):
        _val_fail("value must be finite")
    return number


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(k, str) for k in value)


def _parse_regional_time(value: object, timezone: str, context: str) -> pendulum.DateTime:
    if not isinstance(value, str) or not value.strip():
        return pendulum.now(timezone)
    return parse_datetime_with_default_timezone(value, timezone, context=context)


async def _http_json(  # noqa: PLR0913
    client: httpx.AsyncClient,
    url: str,
    provider: str,
    operation: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> Any:  # noqa: ANN401
    res = await client.get(url, params=params, headers=headers, extensions=api_call_extensions(provider, operation))
    res.raise_for_status()
    return res.json()


def _om_series(mapping: dict[str, object], field: str) -> list[object]:
    if field not in mapping:
        _resp_fail(f"daily forecast missing required field: {field}")
    if not isinstance(values := mapping[field], list):
        _resp_fail(f"daily forecast field must be an array: {field}")
    return list(values)


def _om_at(mapping: dict[str, object], field: str, index: int) -> object:
    if index >= len(values := _om_series(mapping, field)):
        _resp_fail(f"daily forecast field has no value at index {index}: {field}")
    return values[index]


def _wmo_desc(value: object) -> str:
    if type(value) is int:
        if value in _WMO_CODES:
            return _WMO_CODES[value]
        _LOGGER.warning("Unknown Open-Meteo weather code code=%d", value)
    else:
        _LOGGER.warning("Invalid Open-Meteo weather code value_type=%s", type(value).__name__)
    return "Unrecognized weather condition"


def _om_format_day(d: dict[str, object], i: int) -> str:
    return (
        f"{_om_at(d, 'time', i)}: {_wmo_desc(_om_at(d, 'weather_code', i))}, "
        f"{_om_at(d, 'temperature_2m_min', i)}~{_om_at(d, 'temperature_2m_max', i)} °C, "
        f"feels like {_om_at(d, 'apparent_temperature_min', i)}~{_om_at(d, 'apparent_temperature_max', i)} °C, "
        f"expected precipitation {_om_at(d, 'precipitation_sum', i)} mm, "
        f"maximum precipitation probability {_om_at(d, 'precipitation_probability_max', i)}%, "
        f"maximum wind speed {_om_at(d, 'wind_speed_10m_max', i)} km/h, "
        f"maximum gust {_om_at(d, 'wind_gusts_10m_max', i)} km/h, "
        f"dominant wind direction {_om_at(d, 'wind_direction_10m_dominant', i)}°, "
        f"maximum UV index {_om_at(d, 'uv_index_max', i)}"
    )


def _om_daily_peaks(hourly: dict[str, object]) -> tuple[dict[str, object], dict[str, object]]:
    times, aqi_s, pm25_aqi_s, pm25_s = (_om_series(hourly, f) for f in ("time", "us_aqi", "us_aqi_pm2_5", "pm2_5"))
    rows: list[tuple[float, int, float, float]] = []
    for i in range(min(len(times), len(aqi_s), len(pm25_aqi_s), len(pm25_s))):
        with suppress(TypeError, ValueError):
            rows.append((_float_value(aqi_s[i]), i, _float_value(pm25_aqi_s[i]), _float_value(pm25_s[i])))
    aq: dict[str, object] = {}
    if rows:
        aqi, idx, pm25_aqi, pm25 = max(rows, key=lambda r: r[0])
        aq = {"time": times[idx], "us_aqi": aqi, "us_aqi_pm2_5": pm25_aqi, "pm2_5": pm25}
    allergen: dict[str, object] = {}
    for key, _ in POLLEN_TYPES:
        if isinstance(vals := hourly.get(f"{key}_pollen"), list):
            peaks: list[float] = []
            for i in range(min(len(times), len(vals))):
                with suppress(TypeError, ValueError):
                    peaks.append(_float_value(vals[i]))
            if peaks:
                allergen[f"{key}_pollen"] = max(peaks)
    return aq, allergen


def _om_air_quality(
    current: dict[str, object], payload: dict[str, object], time_kind: AirQualityTimeKind
) -> AirQualitySnapshot | None:
    try:
        aqi = round(_float_value(current["us_aqi"]))
        cat, guide = health_guidance(aqi)
        return AirQualitySnapshot(
            "air-quality:open-meteo",
            "Open-Meteo",
            "https://open-meteo.com/en/docs/air-quality-api",
            parse_datetime_with_default_timezone(
                str(current["time"]), str(payload["timezone"]), context="Open-Meteo air-quality update time"
            ),
            time_kind,
            str(aqi),
            "U.S. AQI",
            round(_float_value(current["us_aqi_pm2_5"])),
            _float_value(current["pm2_5"]),
            "μg/m³",
            cat,
            guide,
            "en",
        )
    except (KeyError, TypeError, ValueError) as exc:
        _LOGGER.warning(
            "Weather API optional call failed provider=open-meteo operation=air-quality reason=%s", type(exc).__name__
        )
        return None


def _om_allergen(current: dict[str, object], payload: dict[str, object]) -> AllergenSnapshot | None:
    levels: list[AllergenLevel] = []
    for key, display in POLLEN_TYPES:
        if (raw := current.get(f"{key}_pollen")) is not None:
            with suppress(TypeError, ValueError):
                conc = _float_value(raw)
                levels.append(AllergenLevel(display, allergen_guidance(conc)[0], conc))
    if not levels:
        return None
    overall_cat, overall_guide = allergen_guidance(max(lv.concentration for lv in levels))
    observed_at = None
    if (tv := current.get("time")) is not None and isinstance(tz := payload.get("timezone"), str):
        with suppress(TypeError, ValueError):
            observed_at = parse_datetime_with_default_timezone(str(tv), tz, context="Open-Meteo allergen update time")
    return AllergenSnapshot(
        "allergen:open-meteo",
        "Open-Meteo / CAMS ENSEMBLE pollen allergens",
        "https://open-meteo.com/en/docs/air-quality-api",
        observed_at,
        tuple(levels),
        overall_cat,
        overall_guide,
        "en",
    )


class OpenMeteoProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        weather_base_url: str = OPEN_METEO_WEATHER_BASE_URL,
        air_quality_base_url: str = OPEN_METEO_AIR_QUALITY_BASE_URL,
        api_key: str | None = None,
    ) -> None:
        self._client, self._api_key = client, api_key
        self._weather_url, self._aq_url = weather_base_url.rstrip("/"), air_quality_base_url.rstrip("/")

    async def fetch(
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> WeatherContextSnapshot:
        params: dict[str, str | int | float] = {
            "latitude": latitude,
            "longitude": longitude,
            "daily": _OPEN_METEO_DAILY,
            "current": "relative_humidity_2m",
            "timezone": "auto",
            **(
                {"forecast_days": 2}
                if forecast_date is None
                else {"start_date": str(forecast_date), "end_date": str(forecast_date)}
            ),
            **({"apikey": self._api_key} if self._api_key else {}),
        }
        try:
            payload = await _http_json(
                self._client, f"{self._weather_url}/v1/forecast", "open-meteo", "weather-forecast", params=params
            )
            if not _is_str_dict(daily := payload["daily"]):
                _resp_fail("daily forecast must be an object")
            times = _om_series(daily, "time")
            count = min(2, len(times)) if forecast_date is None else len(times)
            if not (forecast := tuple(_om_format_day(daily, i) for i in range(count))):
                _fail("Open-Meteo returned no daily forecast")
            observed_at = parse_datetime_with_default_timezone(
                str(payload["current"]["time"]), str(payload["timezone"]), context="Open-Meteo weather update time"
            )
        except WeatherContextError:
            raise
        except _RespError as exc:
            _fail(f"Open-Meteo weather forecast parsing failed: {exc}")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _fail(f"Open-Meteo weather forecast failed: {_safe_provider_error(exc)}")
        air_quality, allergen = await self._fetch_air_quality(latitude, longitude, forecast_date)
        return WeatherContextSnapshot(
            "weather:open-meteo",
            "Open-Meteo",
            "https://open-meteo.com/",
            observed_at,
            forecast,
            air_quality=air_quality,
            allergen=allergen,
            output_language="en",
        )

    async def _fetch_air_quality(
        self, latitude: float, longitude: float, forecast_date: pendulum.Date | None
    ) -> tuple[AirQualitySnapshot | None, AllergenSnapshot | None]:
        variables = ",".join(("us_aqi", "us_aqi_pm2_5", "pm2_5", *(f"{k}_pollen" for k, _ in POLLEN_TYPES)))
        params: dict[str, str | int | float] = {
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "auto",
            **(
                {"current": variables}
                if forecast_date is None
                else {"hourly": variables, "start_date": str(forecast_date), "end_date": str(forecast_date)}
            ),
            **({"apikey": self._api_key} if self._api_key else {}),
        }
        try:
            payload = await _http_json(
                self._client, f"{self._aq_url}/v1/air-quality", "open-meteo", "air-quality", params=params
            )
            if not _is_str_dict(payload):
                _resp_fail("air-quality response must be an object")
            if forecast_date is None:
                if not _is_str_dict(aq_vals := payload["current"]):
                    _resp_fail("current air quality must be an object")
                allergen_vals = aq_vals
            else:
                if not _is_str_dict(hourly := payload["hourly"]):
                    _resp_fail("hourly air quality must be an object")
                aq_vals, allergen_vals = _om_daily_peaks(hourly)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, _RespError) else _safe_provider_error(exc)
            _LOGGER.warning(
                "Weather API optional call failed provider=open-meteo operation=air-quality reason=%s", reason
            )
            return None, None
        time_kind = AirQualityTimeKind.FORECAST if forecast_date is not None else AirQualityTimeKind.OBSERVATION
        return _om_air_quality(aq_vals, payload, time_kind), _om_allergen(allergen_vals, payload)


class QWeatherJWTAuthenticator:
    def __init__(
        self,
        *,
        project_id: str,
        credential_id: str,
        private_key_base64: str,
        lifetime_seconds: int = 900,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not 1 <= lifetime_seconds <= 86_400:  # noqa: PLR2004
            _val_fail("QWeather JWT lifetime must be between 1 and 86400 seconds")
        self._project_id, self._credential_id = project_id, credential_id
        try:
            self._private_key = base64.b64decode(private_key_base64, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            _val_fail("QWeather private key must be a Base64-encoded UTF-8 PEM")
        self._lifetime_seconds, self._clock = lifetime_seconds, clock

    def authorization_header(self) -> str:
        iat = int(self._clock()) - 30
        token = jwt.encode(
            {"sub": self._project_id, "iat": iat, "exp": iat + self._lifetime_seconds},
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._credential_id},
        )
        return f"Bearer {token}"


def _qw_status(value: object) -> str:
    return value if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdigit() else "invalid"  # noqa: PLR2004


def _qw_format_day(item: object, language: str) -> str:
    if not _is_str_dict(item):
        msg = "daily forecast entries must be objects"
        raise TypeError(msg)
    if missing := next((f for f in _REQUIRED_QW_DAILY if f not in item), None):
        _resp_fail(f"daily forecast missing required field: {missing}")
    return localized_labels(language, _QWEATHER_FORMATS)["day"].format(
        date=item["fxDate"],
        day=item["textDay"],
        night=item["textNight"],
        minimum=item["tempMin"],
        maximum=item["tempMax"],
        wind=item["windDirDay"],
        scale=item["windScaleDay"],
        humidity=item["humidity"],
        precipitation=item["precip"],
    )


def _qw_obj(payload: dict[str, object], key: str) -> dict[str, object]:
    if not _is_str_dict(value := payload.get(key, {})):
        _val_fail(f"{key} must be an object")
    return value


def _qw_air_quality(
    payload: dict[str, object],
    source_url: str,
    effective_at: pendulum.DateTime | None,
    time_kind: AirQualityTimeKind,
    output_language: str,
) -> AirQualitySnapshot:
    labels = localized_labels(output_language, _QWEATHER_FORMATS)
    if not isinstance(indexes := payload["indexes"], list) or not indexes or not _is_str_dict(index := indexes[0]):
        _val_fail("indexes must contain at least one object")
    if not isinstance(pollutants := payload["pollutants"], list):
        _val_fail("pollutants must be a list")
    if (pm25 := next((v for v in pollutants if _is_str_dict(v) and v.get("code") == "pm2p5"), None)) is None:
        _val_fail("pollutants does not contain pm2p5")
    conc, health = _qw_obj(pm25, "concentration"), _qw_obj(index, "health")
    advice = _qw_obj(health, "advice")
    code, std_name = str(index["code"]), str(index.get("name") or index["code"])
    standard = std_name if std_name == code else labels["aqi_standard"].format(name=std_name, code=code)
    sub_indexes = pm25.get("subIndexes", ())
    pm25_aqi = (
        next((_float_value(v["aqi"]) for v in sub_indexes if _is_str_dict(v) and v.get("code") == code), None)
        if isinstance(sub_indexes, list)
        else None
    )
    conc_val, conc_unit = conc.get("value"), conc.get("unit")
    _float_value(index["aqi"])
    return AirQualitySnapshot(
        "air-quality:qweather",
        "QWeather",
        source_url,
        effective_at,
        time_kind,
        str(index.get("aqiDisplay", index["aqi"])),
        standard,
        pm25_aqi,
        None if conc_val is None else _float_value(conc_val),
        None if conc_unit is None else str(conc_unit),
        str(index.get("category", labels["unknown"])),
        str(advice.get("generalPopulation") or health.get("effect", "")),
        output_language,
    )


class QWeatherProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        authenticator: QWeatherJWTAuthenticator,
        base_url: str,
        index_types: tuple[str, ...] | None = None,
        output_language: str = "zh-CN",
    ) -> None:
        self._client, self._authenticator, self._base_url = client, authenticator, base_url
        self._output_language = match_language(output_language, _QWEATHER_LANGS, "zh-CN")
        self._api_language = _QWEATHER_LANGS[self._output_language]
        self._index_types = index_types or _DEFAULT_INDEX_TYPES

    async def _get_json(
        self, path: str, params: dict[str, str], headers: dict[str, str], operation: str, label: str
    ) -> dict[str, object]:
        payload = await _http_json(
            self._client, f"{self._base_url}{path}", "qweather", operation, params=params, headers=headers
        )
        if not _is_str_dict(payload):
            _resp_fail(f"{label} response must be an object")
        return payload

    async def fetch(  # noqa: C901
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> WeatherContextSnapshot:
        operation, loc = "authentication", f"{longitude:.2f},{latitude:.2f}"
        try:
            headers = {"Authorization": self._authenticator.authorization_header()}
            operation = "weather forecast"
            weather_payload = await self._get_json(
                "/v7/weather/3d",
                {"location": loc, "lang": self._api_language, "unit": "m"},
                headers,
                "weather-forecast",
                "weather",
            )
            if weather_payload.get("code") != "200":
                _fail(f"QWeather returned a non-success weather status code={_qw_status(weather_payload.get('code'))}")
            operation = "weather forecast parsing"
            if not isinstance(daily := weather_payload.get("daily", []), list):
                _resp_fail("daily forecast must be an array")
            forecast_index: int | None = None
            if forecast_date is None:
                selected = daily[:2]
            else:
                matches = [
                    (i, d) for i, d in enumerate(daily) if isinstance(d, dict) and d.get("fxDate") == str(forecast_date)
                ]
                selected = [d for _, d in matches]
                if matches:
                    forecast_index = matches[0][0]
            if not (weather_forecast := tuple(_qw_format_day(item, self._output_language) for item in selected)):
                _fail(
                    "QWeather returned no daily forecast"
                    if forecast_date is None
                    else f"QWeather returned no forecast for {forecast_date}"
                )
            indices_payload, lifestyle_advice, allergen_available = await self._fetch_indices(
                loc, headers, forecast_date, forecast_index
            )
            source_url = str(
                weather_payload.get("fxLink") or indices_payload.get("fxLink") or "https://www.qweather.com/"
            )
            update_time = weather_payload.get("updateTime")
            if not isinstance(update_time, str) or not update_time.strip():
                update_time = indices_payload.get("updateTime")
            if not isinstance(update_time, str) or not update_time.strip():
                _fail("QWeather response is missing a non-empty updateTime")
            observed_at = parse_datetime_with_default_timezone(
                update_time.strip(), "Asia/Shanghai", context="QWeather update time"
            )
        except WeatherContextError:
            raise
        except _RespError as exc:
            _fail(f"QWeather {operation} failed: {exc}")
        except (httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
            _fail(f"QWeather {operation} failed: {_safe_provider_error(exc)}")
        air_quality = await self._fetch_air_quality(latitude, longitude, headers, source_url, forecast_index)
        return WeatherContextSnapshot(
            "weather:qweather",
            "QWeather",
            source_url,
            observed_at,
            weather_forecast,
            lifestyle_advice=lifestyle_advice,
            air_quality=air_quality,
            allergen_advice_available=allergen_available,
            output_language=self._output_language,
        )

    async def _fetch_indices(
        self, loc: str, headers: dict[str, str], forecast_date: pendulum.Date | None, forecast_index: int | None
    ) -> tuple[dict[str, object], tuple[str, ...], bool]:
        try:
            payload = await self._get_json(
                f"/v7/indices/{'3d' if forecast_index else '1d'}",
                {"type": ",".join(self._index_types), "location": loc, "lang": self._api_language},
                headers,
                "lifestyle-indices",
                "indices",
            )
            if payload.get("code") != "200":
                _resp_fail(f"non-success indices status code={_qw_status(payload.get('code'))}")
            if not isinstance(raw := payload.get("daily", []), list):
                _resp_fail("daily indices must be an array")
            daily = tuple(
                item
                for item in raw
                if _is_str_dict(item) and (forecast_date is None or item.get("date") == str(forecast_date))
            )
            if forecast_date is None and len(daily) != len(raw):
                msg = "daily indices must contain objects"
                raise TypeError(msg)  # noqa: TRY301
            lb = localized_labels(self._output_language, _QWEATHER_FORMATS)
            advice = tuple(
                lb["lifestyle"].format(
                    name=str(i["name"]),
                    category=str(i.get("category", lb["unknown"])),
                    text=str(i.get("text") or lb["no_details"]),
                )
                for i in daily
            )
            return payload, advice, any(str(i.get("type")) == "7" for i in daily)
        except (httpx.HTTPError, _RespError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, _RespError) else _safe_provider_error(exc)
            _LOGGER.warning(
                "Weather API optional call failed provider=qweather operation=lifestyle-indices reason=%s", reason
            )
            return {}, (), False

    async def _fetch_air_quality(
        self, latitude: float, longitude: float, headers: dict[str, str], source_url: str, forecast_index: int | None
    ) -> AirQualitySnapshot | None:
        try:
            endpoint = "current" if forecast_index is None else "daily"
            payload = await self._get_json(
                f"/airquality/v1/{endpoint}/{latitude:.2f}/{longitude:.2f}",
                {"lang": self._api_language},
                headers,
                "air-quality",
                "air-quality",
            )
            effective_at, time_kind = None, AirQualityTimeKind.OBSERVATION
            if forecast_index is not None:
                days = payload["days"]
                if (
                    not isinstance(days, list)
                    or forecast_index >= len(days)
                    or not _is_str_dict(day := days[forecast_index])
                ):
                    _val_fail("daily air-quality forecast is unavailable")
                payload = day
                effective_at = parse_datetime_with_default_timezone(
                    str(payload["forecastStartTime"]),
                    "Asia/Shanghai",
                    context="QWeather air-quality forecast start time",
                )
                time_kind = AirQualityTimeKind.FORECAST
            return _qw_air_quality(payload, source_url, effective_at, time_kind, self._output_language)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _LOGGER.warning(
                "Weather API optional call failed provider=qweather operation=air-quality reason=%s",
                _safe_provider_error(exc),
            )
            return None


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
            city = data["city"]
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
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            msg = "AQICN request or response validation failed"
            raise AirQualityError(msg) from None
        category, guidance = health_guidance(aqi)
        return AirQualitySnapshot(
            "air-quality:aqicn",
            str(city.get("name", "AQICN")),
            str(city["url"]),
            observed_at,
            AirQualityTimeKind.OBSERVATION,
            str(aqi),
            "US EPA",
            round(float(pm25_val)) if pm25_val is not None else None,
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
                    for field, label in (("weathers", f"{name}: "), ("winds", f"{name}の風: ")):
                        vals = area.get(field)
                        if isinstance(vals, list) and idx < len(vals) and isinstance(vals[idx], str) and vals[idx]:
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


def air_quality_to_document(snapshot: AirQualitySnapshot) -> SourceDocument:
    lb = localized_labels(snapshot.output_language, _AQ_LABELS)
    effective = snapshot.effective_at.to_iso8601_string() if snapshot.effective_at is not None else lb["unavailable"]
    t_label = lb["forecast_time"] if snapshot.time_kind is AirQualityTimeKind.FORECAST else lb["observation_time"]
    conc = (
        f"{snapshot.pm25_concentration:g} {snapshot.pm25_unit}"
        if snapshot.pm25_concentration is not None and snapshot.pm25_unit
        else lb["unavailable"]
    )
    pm25_aqi = lb["unavailable"] if snapshot.pm25_aqi is None else f"{snapshot.pm25_aqi:g}"
    aqi = lb["aqi"].format(aqi=snapshot.aqi_display, standard=snapshot.aqi_standard, category=snapshot.category)
    pm25_idx = lb["pm25_aqi"].format(value=pm25_aqi, standard=snapshot.aqi_standard)
    pm25, health = lb["pm25"].format(concentration=conc), lb["health"].format(guidance=snapshot.health_guidance)
    return SourceDocument(
        snapshot.source_id,
        snapshot.source_name,
        snapshot.source_url,
        "\n".join((f"{t_label}{lb['separator']}{effective}", aqi, pm25_idx, pm25, health)),
        language=snapshot.output_language,
        history_summary=(
            f"{t_label}{lb['separator']}{effective}\n"
            f"{lb['aqi_summary'].format(aqi=snapshot.aqi_display, category=snapshot.category)}\n"
            f"{lb['pm25_summary'].format(value=pm25_aqi, concentration=conc)}"
        ),
        history_value="\n".join(
            (lb["time_kind"].format(kind=lb[snapshot.time_kind.value]), aqi, pm25_idx, pm25, health)
        ),
    )


def allergen_to_document(snapshot: AllergenSnapshot) -> SourceDocument:
    lb = localized_labels(snapshot.output_language, _ALLERGEN_LABELS)
    sep = lb["separator"]
    observed = snapshot.observed_at.to_iso8601_string() if snapshot.observed_at is not None else lb["unavailable"]
    levels = (
        "\n".join(
            lb["level"].format(name=lv.name, concentration=lv.concentration, category=lv.category)
            for lv in snapshot.levels
        )
        or lb["unavailable"]
    )
    tail = (
        f"{lb['allergens']}{sep}\n{levels}\n"
        f"{lb['overall']}{sep}{snapshot.overall_category}\n"
        f"{lb['health']}{sep}{snapshot.health_guidance}"
    )
    return SourceDocument(
        snapshot.source_id,
        snapshot.source_name,
        snapshot.source_url,
        f"{lb['observed_at']}{sep}{observed}\n{tail}",
        language=snapshot.output_language,
        has_allergen_information=True,
        history_summary=f"{lb['observed_at']}{sep}{observed}\n{lb['count']}{sep}{len(snapshot.levels)}\n{lb['overall']}{sep}{snapshot.overall_category}",
        history_value=tail,
    )


def snapshot_to_documents(snapshot: WeatherContextSnapshot) -> tuple[SourceDocument, ...]:
    lb = localized_labels(snapshot.output_language, _WEATHER_DOC_LABELS)
    weather = "\n".join(f"- {item}" for item in snapshot.weather_forecast)
    lifestyle = "\n".join(f"- {item}" for item in snapshot.lifestyle_advice) or lb["unavailable"]
    summary = snapshot.weather_forecast[0] if snapshot.weather_forecast else lb["unavailable"]
    sep, sec, obs = lb["separator"], lb["section_separator"], snapshot.observed_at.to_iso8601_string()
    history_value = f"{lb['forecast']}{sec}\n{weather}\n{lb['lifestyle']}{sec}\n{lifestyle}"
    docs = [
        SourceDocument(
            snapshot.source_id,
            snapshot.source_name,
            snapshot.source_url,
            f"{lb['updated_at']}{sep}{obs}\n{history_value}",
            language=snapshot.output_language,
            has_allergen_information=snapshot.allergen_advice_available,
            history_summary=f"{lb['updated_at']}{sep}{obs}\n{lb['summary']}{sep}{summary}\n{lb['lifestyle_count']}{sep}{len(snapshot.lifestyle_advice)}",
            history_value=history_value,
        )
    ]
    if snapshot.air_quality is not None:
        docs.append(air_quality_to_document(snapshot.air_quality))
    if snapshot.allergen is not None:
        docs.append(allergen_to_document(snapshot.allergen))
    return tuple(docs)


async def _call_logged(
    name: str, provider: WeatherContextProvider, latitude: float, longitude: float, forecast_date: pendulum.Date | None
) -> WeatherContextSnapshot:
    started = time.monotonic()
    _LOGGER.info("Weather API call started provider=%s", name)
    try:
        snapshot = await provider.fetch(latitude, longitude, forecast_date=forecast_date)
    except UnsupportedForecastDateError:
        with suppress(Exception):
            _LOGGER.info(
                "Weather API call skipped provider=%s duration_ms=%d forecast_date=%s reason=unsupported-forecast-date",
                name,
                round((time.monotonic() - started) * 1000),
                forecast_date,
            )
        raise
    except Exception as exc:
        _LOGGER.warning(
            "Weather API call failed provider=%s duration_ms=%d reason=%s",
            name,
            round((time.monotonic() - started) * 1000),
            type(exc).__name__,
        )
        raise
    _LOGGER.info(
        "Weather API call succeeded provider=%s duration_ms=%d source_id=%s observed_at=%s",
        name,
        round((time.monotonic() - started) * 1000),
        snapshot.source_id,
        snapshot.observed_at.to_iso8601_string(),
    )
    return snapshot


@dataclass(frozen=True, slots=True)
class CapabilityProviderSet:
    weather_providers: tuple[tuple[str, WeatherContextProvider], ...]
    air_quality: AQICNProvider | None = None
    supplements: tuple[tuple[str, WeatherContextProvider], ...] = ()

    def __post_init__(self) -> None:
        if not self.weather_providers:
            _val_fail("At least one weather context provider is required")

    async def fetch(
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> WeatherContextSnapshot:
        snapshot: WeatherContextSnapshot | None = None
        for name, provider in self.weather_providers[:-1]:
            with suppress(WeatherContextError):
                snapshot = await _call_logged(name, provider, latitude, longitude, forecast_date)
                break
        if snapshot is None:
            snapshot = await _call_logged(*self.weather_providers[-1], latitude, longitude, forecast_date)
        if snapshot.air_quality is not None or forecast_date is not None:
            return snapshot
        if self.air_quality is None:
            _fail("Weather source did not provide air quality; configure AQICN_API_TOKEN")
        try:
            tz_spec = datetime_timezone_specifier(snapshot.observed_at, context="Weather snapshot time")
            aq = await self.air_quality.fetch(latitude, longitude, tz_spec)
        except AirQualityError:
            _fail("Weather source did not provide air quality and AQICN fallback failed")
        return replace(snapshot, air_quality=aq)

    async def fetch_all(
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> tuple[WeatherContextSnapshot, ...]:
        snapshots = [await self.fetch(latitude, longitude, forecast_date=forecast_date)]
        for name, provider in self.supplements:
            with suppress(WeatherContextError, ValueError):
                snapshots.append(await _call_logged(name, provider, latitude, longitude, forecast_date))
        return tuple(snapshots)


def weather_context_provider(  # noqa: C901, PLR0913
    client: httpx.AsyncClient,
    location: ResolvedLocation,
    *,
    configured_providers: tuple[str, ...] | None = None,
    qweather_project_id: str | None = None,
    qweather_credential_id: str | None = None,
    qweather_private_key: str | None = None,
    qweather_jwt_lifetime_seconds: int = 900,
    qweather_base_url: str | None = None,
    nea_api_key: str | None = None,
    open_meteo_api_key: str | None = None,
    aqicn_api_token: str | None = None,
) -> CapabilityProviderSet:
    names = weather_providers_for(location, configured_providers)
    if (
        configured_providers is not None
        and WeatherProviderName.NEA_SINGAPORE in configured_providers
        and WeatherProviderName.NEA_SINGAPORE not in names
    ):
        _ROOT_LOGGER.warning(
            "Skipping explicit NEA provider reason=%s",
            "missing-country-code" if location.country_code is None else "known-non-singapore-country",
        )
    jma_ok = location.jma_office_code is not None and location.country_code in {None, "JP"}
    if configured_providers is not None and WeatherProviderName.JMA_JAPAN in names and not jma_ok:
        _ROOT_LOGGER.warning(
            "Skipping explicit JMA provider reason=%s",
            "missing-jma-office-code" if location.jma_office_code is None else "known-non-japan-country",
        )
    main_names = [n for n in names if n not in LOCAL_WEATHER_CAPABILITY_PROVIDERS]
    supp_names = [
        n for n in names if n in LOCAL_WEATHER_CAPABILITY_PROVIDERS and (n != WeatherProviderName.JMA_JAPAN or jma_ok)
    ]
    if not main_names:
        main_names, supp_names = supp_names, []
    qw_ready = all((qweather_project_id, qweather_credential_id, qweather_private_key, qweather_base_url))

    def build(n: str) -> WeatherContextProvider:
        if n == WeatherProviderName.QWEATHER:
            auth = QWeatherJWTAuthenticator(
                project_id=qweather_project_id or "",
                credential_id=qweather_credential_id or "",
                private_key_base64=qweather_private_key or "",
                lifetime_seconds=qweather_jwt_lifetime_seconds,
            )
            return QWeatherProvider(
                client, authenticator=auth, base_url=qweather_base_url or "", output_language=location.summary_language
            )
        if n == WeatherProviderName.OPEN_METEO:
            return OpenMeteoProvider(client, api_key=open_meteo_api_key)
        if n == WeatherProviderName.NEA_SINGAPORE:
            return NEASingaporeNowcastProvider(client, api_key=nea_api_key)
        if n == WeatherProviderName.JMA_JAPAN:
            if location.jma_office_code is None:
                _val_fail("JMA provider requires locations.json jma_office_code")
            return JMAJapanForecastProvider(client, office_code=location.jma_office_code)
        _val_fail(f"Unsupported weather provider: {n}")

    main_pairs: list[tuple[str, WeatherContextProvider]] = []
    for name in main_names:
        if name == WeatherProviderName.QWEATHER and not qw_ready:
            if configured_providers is not None:
                _val_fail("Explicit QWeather provider is missing JWT configuration")
            continue
        main_pairs.append((name, build(name)))
    if not main_pairs:
        _val_fail("No configured weather provider is available")
    supp_pairs = tuple((n, build(n)) for n in supp_names)
    _ROOT_LOGGER.info("Weather provider order providers=%s", ",".join(n for n, _ in (*main_pairs, *supp_pairs)))
    aq = AQICNProvider(client, token=aqicn_api_token) if aqicn_api_token else None
    return CapabilityProviderSet(weather_providers=tuple(main_pairs), air_quality=aq, supplements=supp_pairs)
