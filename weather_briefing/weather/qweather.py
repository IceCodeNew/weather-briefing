from __future__ import annotations

import base64
import binascii
import logging
import time
from typing import TYPE_CHECKING, Protocol

import httpx
import jwt

from weather_briefing.api_client import api_call_extensions
from weather_briefing.languages import LanguageSupport, localized_labels
from weather_briefing.localization import localization_table
from weather_briefing.models import AirQualitySnapshot, AirQualityTimeKind, WeatherContextSnapshot
from weather_briefing.time_utils import parse_datetime_with_default_timezone

from .base import WeatherContextError, _float_value, _is_string_keyed_dict, _safe_provider_error

if TYPE_CHECKING:
    from collections.abc import Callable

    import pendulum

_LOGGER = logging.getLogger("weather_briefing.weather_context")
QWEATHER_LANGUAGE_SUPPORT = LanguageSupport(
    default="zh-CN",
    supported=("zh-CN", "zh-TW", "en", "ja"),
    api_codes=(("zh-CN", "zh"), ("zh-TW", "zh-hant"), ("en", "en"), ("ja", "ja")),
)
_QWEATHER_FORMATS = localization_table("qweather")
_DEFAULT_INDEX_TYPES = ("1", "3", "6", "7", "8", "15")
_ALLERGEN_INDEX_TYPE = "7"
_REQUIRED_DAILY_FIELDS = (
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


class _QWeatherResponseError(ValueError):
    pass


class QWeatherAuthenticator(Protocol):
    def authorization_header(self) -> str: ...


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
            msg = "QWeather JWT lifetime must be between 1 and 86400 seconds"
            raise ValueError(msg)
        self._project_id = project_id
        self._credential_id = credential_id
        try:
            self._private_key = base64.b64decode(private_key_base64, validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            msg = "QWeather private key must be a Base64-encoded UTF-8 PEM"
            raise ValueError(msg) from None
        self._lifetime_seconds = lifetime_seconds
        self._clock = clock

    def authorization_header(self) -> str:
        iat = int(self._clock()) - 30
        token = jwt.encode(
            {"sub": self._project_id, "iat": iat, "exp": iat + self._lifetime_seconds},
            self._private_key,
            algorithm="EdDSA",
            headers={"kid": self._credential_id},
        )
        return f"Bearer {token}"


def _safe_status(value: object) -> str:
    return value if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdigit() else "invalid"  # noqa: PLR2004


def _format_day(item: object, language: str) -> str:
    if not _is_string_keyed_dict(item):
        msg = "daily forecast entries must be objects"
        raise TypeError(msg)
    if missing := next((f for f in _REQUIRED_DAILY_FIELDS if f not in item), None):
        msg = f"daily forecast missing required field: {missing}"
        raise _QWeatherResponseError(msg)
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


def _format_lifestyle(item: dict[str, object], language: str) -> str:
    labels = localized_labels(language, _QWEATHER_FORMATS)
    return labels["lifestyle"].format(
        name=str(item["name"]),
        category=str(item.get("category", labels["unknown"])),
        text=str(item.get("text") or labels["no_details"]),
    )


def _mapping_or_empty(payload: dict[str, object], key: str) -> dict[str, object]:
    value = payload.get(key, {})
    if not _is_string_keyed_dict(value):
        msg = f"{key} must be an object"
        raise ValueError(msg)
    return value


def _air_quality_snapshot(
    payload: dict[str, object],
    source_url: str,
    effective_at: pendulum.DateTime | None,
    time_kind: AirQualityTimeKind,
    output_language: str,
) -> AirQualitySnapshot:
    labels = localized_labels(output_language, _QWEATHER_FORMATS)
    indexes = payload["indexes"]
    if not isinstance(indexes, list) or not indexes or not _is_string_keyed_dict(indexes[0]):
        msg = "indexes must contain at least one object"
        raise ValueError(msg)
    index = indexes[0]
    pollutants = payload["pollutants"]
    if not isinstance(pollutants, list):
        msg = "pollutants must be a list"
        raise ValueError(msg)  # noqa: TRY004
    pm25 = next((v for v in pollutants if _is_string_keyed_dict(v) and v.get("code") == "pm2p5"), None)
    if pm25 is None:
        msg = "pollutants does not contain pm2p5"
        raise ValueError(msg)
    conc = _mapping_or_empty(pm25, "concentration")
    health = _mapping_or_empty(index, "health")
    advice = _mapping_or_empty(health, "advice")
    code = str(index["code"])
    std_name = str(index.get("name") or code)
    standard = std_name if std_name == code else labels["aqi_standard"].format(name=std_name, code=code)
    sub_indexes = pm25.get("subIndexes", ())
    pm25_aqi = (
        next(
            (_float_value(v["aqi"]) for v in sub_indexes if _is_string_keyed_dict(v) and v.get("code") == code),
            None,
        )
        if isinstance(sub_indexes, list)
        else None
    )
    conc_val, conc_unit = conc.get("value"), conc.get("unit")
    return AirQualitySnapshot(
        source_id="air-quality:qweather",
        source_name="QWeather",
        source_url=source_url,
        effective_at=effective_at,
        time_kind=time_kind,
        aqi=_float_value(index["aqi"]),
        aqi_display=str(index.get("aqiDisplay", index["aqi"])),
        aqi_standard=standard,
        pm25_aqi=pm25_aqi,
        pm25_concentration=None if conc_val is None else _float_value(conc_val),
        pm25_unit=None if conc_unit is None else str(conc_unit),
        category=str(index.get("category", labels["unknown"])),
        health_guidance=str(advice.get("generalPopulation") or health.get("effect", "")),
        output_language=output_language,
    )


class QWeatherProvider:
    language_support = QWEATHER_LANGUAGE_SUPPORT

    @property
    def output_language(self) -> str:
        return self._output_language

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        authenticator: QWeatherAuthenticator,
        base_url: str,
        index_types: tuple[str, ...] | None = None,
        output_language: str = "zh-CN",
    ) -> None:
        self._client = client
        self._authenticator = authenticator
        self._base_url = base_url
        self._output_language = QWEATHER_LANGUAGE_SUPPORT.match(output_language)
        self._api_language = QWEATHER_LANGUAGE_SUPPORT.api_code(self._output_language)
        self._index_types = index_types or _DEFAULT_INDEX_TYPES

    async def _get_json(
        self,
        path: str,
        params: dict[str, str],
        headers: dict[str, str],
        operation: str,
        label: str,
    ) -> dict[str, object]:
        response = await self._client.get(
            f"{self._base_url}{path}",
            params=params,
            headers=headers,
            extensions=api_call_extensions("qweather", operation),
        )
        response.raise_for_status()
        payload = response.json()
        if not _is_string_keyed_dict(payload):
            msg = f"{label} response must be an object"
            raise _QWeatherResponseError(msg)
        return payload

    async def fetch(  # noqa: C901
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        operation = "authentication"
        loc = f"{longitude:.2f},{latitude:.2f}"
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
                msg = f"QWeather returned a non-success weather status code={_safe_status(weather_payload.get('code'))}"
                raise WeatherContextError(msg)  # noqa: TRY301
            operation = "weather forecast parsing"
            daily = weather_payload.get("daily", [])
            if not isinstance(daily, list):
                msg = "daily forecast must be an array"
                raise _QWeatherResponseError(msg)  # noqa: TRY301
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
            weather_forecast = tuple(_format_day(item, self._output_language) for item in selected)
            if not weather_forecast:
                msg = (
                    "QWeather returned no daily forecast"
                    if forecast_date is None
                    else f"QWeather returned no forecast for {forecast_date}"
                )
                raise WeatherContextError(msg)  # noqa: TRY301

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
                msg = "QWeather response is missing a non-empty updateTime"
                raise WeatherContextError(msg)  # noqa: TRY301
            observed_at = parse_datetime_with_default_timezone(
                update_time.strip(), "Asia/Shanghai", context="QWeather update time"
            )
        except WeatherContextError:
            raise
        except _QWeatherResponseError as exc:
            msg = f"QWeather {operation} failed: {exc}"
            raise WeatherContextError(msg) from None
        except (httpx.HTTPError, jwt.PyJWTError, KeyError, TypeError, ValueError) as exc:
            msg = f"QWeather {operation} failed: {_safe_provider_error(exc)}"
            raise WeatherContextError(msg) from None

        air_quality = await self._fetch_air_quality(latitude, longitude, headers, source_url, forecast_index)
        return WeatherContextSnapshot(
            source_id="weather:qweather",
            source_name="QWeather",
            source_url=source_url,
            observed_at=observed_at,
            weather_forecast=weather_forecast,
            lifestyle_advice=lifestyle_advice,
            air_quality=air_quality,
            allergen_advice_available=allergen_available,
            output_language=self._output_language,
        )

    async def fetch_for_date(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)

    async def _fetch_indices(
        self,
        loc: str,
        headers: dict[str, str],
        forecast_date: pendulum.Date | None,
        forecast_index: int | None,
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
                msg = f"non-success indices status code={_safe_status(payload.get('code'))}"
                raise _QWeatherResponseError(msg)  # noqa: TRY301
            raw = payload.get("daily", [])
            if not isinstance(raw, list):
                msg = "daily indices must be an array"
                raise _QWeatherResponseError(msg)  # noqa: TRY301
            daily = tuple(
                item
                for item in raw
                if _is_string_keyed_dict(item) and (forecast_date is None or item.get("date") == str(forecast_date))
            )
            if forecast_date is None and len(daily) != len(raw):
                msg = "daily indices must contain objects"
                raise TypeError(msg)  # noqa: TRY301
            advice = tuple(_format_lifestyle(item, self._output_language) for item in daily)
            allergen = any(str(item.get("type")) == _ALLERGEN_INDEX_TYPE for item in daily)
        except (httpx.HTTPError, _QWeatherResponseError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, _QWeatherResponseError) else _safe_provider_error(exc)
            _LOGGER.warning(
                "Weather API optional call failed provider=qweather operation=lifestyle-indices reason=%s", reason
            )
            return {}, (), False
        else:
            return payload, advice, allergen

    async def _fetch_air_quality(
        self,
        latitude: float,
        longitude: float,
        headers: dict[str, str],
        source_url: str,
        forecast_index: int | None,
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
            effective_at = None
            time_kind = AirQualityTimeKind.OBSERVATION
            if forecast_index is not None:
                days = payload["days"]
                if (
                    not isinstance(days, list)
                    or forecast_index >= len(days)
                    or not _is_string_keyed_dict(days[forecast_index])
                ):
                    msg = "daily air-quality forecast is unavailable"
                    raise ValueError(msg)  # noqa: TRY301
                payload = days[forecast_index]
                effective_at = parse_datetime_with_default_timezone(
                    str(payload["forecastStartTime"]),
                    "Asia/Shanghai",
                    context="QWeather air-quality forecast start time",
                )
                time_kind = AirQualityTimeKind.FORECAST
            return _air_quality_snapshot(payload, source_url, effective_at, time_kind, self._output_language)
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _LOGGER.warning(
                "Weather API optional call failed provider=qweather operation=air-quality reason=%s",
                _safe_provider_error(exc),
            )
            return None
