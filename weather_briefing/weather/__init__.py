from __future__ import annotations

import logging
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from math import isfinite
from typing import TYPE_CHECKING, Any, NoReturn, Protocol, TypeGuard

import httpx
import pendulum

from weather_briefing.api_client import api_call_extensions
from weather_briefing.i18n import localization_table, localized_labels
from weather_briefing.models import (
    LOCAL_WEATHER_CAPABILITY_PROVIDERS,
    AirQualitySnapshot,
    AirQualityTimeKind,
    AllergenSnapshot,
    SourceDocument,
    WeatherContextSnapshot,
    WeatherProviderName,
    normalize_jma_office_code,
)
from weather_briefing.time_utils import datetime_timezone_specifier, parse_datetime_with_default_timezone

if TYPE_CHECKING:
    from weather_briefing.config import Settings
    from weather_briefing.models import ResolvedLocation

_LOGGER = logging.getLogger("weather_briefing.weather_context")
_ROOT_LOGGER = logging.getLogger("weather_briefing")
_WEATHER_DOC_LABELS = localization_table("weather_document")
_AQ_LABELS = localization_table("air_quality")
_ALLERGEN_LABELS = localization_table("allergen")

AQICN_BASE_URL = "https://api.waqi.info"
JMA_FORECAST_BASE_URL = "https://www.jma.go.jp/bosai/forecast/data/forecast"
NEA_BASE_URL = "https://api-open.data.gov.sg"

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


class WeatherContextProvider(Protocol):
    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot: ...


def _fail(msg: str) -> NoReturn:
    raise WeatherContextError(msg)


def _band_lookup(value: float, bands: tuple[tuple[float | None, str, str], ...]) -> tuple[str, str]:
    for maximum, category, guidance in bands:
        if maximum is None or value <= maximum:
            return category, guidance
    return bands[-1][1], bands[-1][2]  # pragma: no cover - unbounded final band


def health_guidance(aqi: int) -> tuple[str, str]:
    return _band_lookup(aqi, _AQI_BANDS)


def allergen_guidance(concentration: float) -> tuple[str, str]:
    if not isfinite(concentration) or concentration < 0:
        msg = "Pollen concentration must be finite and non-negative"
        raise ValueError(msg)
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
        msg = "value must be finite"
        raise ValueError(msg)
    return number


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(k, str) for k in value)


def _parse_regional_time(value: object, timezone: str, context: str) -> pendulum.DateTime:
    if not isinstance(value, str) or not value.strip():
        return pendulum.now(timezone)
    return parse_datetime_with_default_timezone(value, timezone, context=context)


class AQICNProvider:
    def __init__(self, client: httpx.AsyncClient, *, token: str, base_url: str = AQICN_BASE_URL) -> None:
        self._client, self._token, self._base_url = client, token, base_url.rstrip("/")

    async def fetch(self, latitude: float, longitude: float, timezone: str) -> AirQualitySnapshot:
        try:
            res = await self._client.get(
                f"{self._base_url}/feed/geo:{latitude};{longitude}/",
                params={"token": self._token},
                extensions=api_call_extensions("aqicn", "air-quality"),
            )
            res.raise_for_status()
            payload = res.json()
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
            aqi,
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
            msg = "JMA office code must contain six digits"
            raise ValueError(msg)
        self._client, self._base_url, self._office_code = client, base_url.rstrip("/"), normalized

    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot:  # noqa: ARG002
        return await self._fetch(None)

    async def fetch_for_date(
        self,
        latitude: float,  # noqa: ARG002
        longitude: float,  # noqa: ARG002
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self._fetch(forecast_date)

    async def _fetch(self, forecast_date: pendulum.Date | None) -> WeatherContextSnapshot:  # noqa: C901
        try:
            res = await self._client.get(
                f"{self._base_url}/{self._office_code}.json", extensions=api_call_extensions("jma-jp", "forecast")
            )
            res.raise_for_status()
            payload = res.json()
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
                    weathers, winds = area.get("weathers"), area.get("winds")
                    if (
                        isinstance(weathers, list)
                        and idx < len(weathers)
                        and isinstance(weathers[idx], str)
                        and weathers[idx]
                    ):
                        lines.append(f"{name}: {weathers[idx]}")
                    if isinstance(winds, list) and idx < len(winds) and isinstance(winds[idx], str) and winds[idx]:
                        lines.append(f"{name}の風: {winds[idx]}")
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

    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot:  # noqa: ARG002
        headers = {"x-api-key": self._api_key} if self._api_key else {}
        try:
            res = await self._client.get(
                f"{self._base_url}/v2/real-time/api/two-hr-forecast",
                headers=headers,
                extensions=api_call_extensions("nea-sg", "two-hour-nowcast"),
            )
            res.raise_for_status()
            payload = res.json()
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


async def fetch_weather_context(
    provider: WeatherContextProvider, latitude: float, longitude: float, forecast_date: pendulum.Date | None
) -> WeatherContextSnapshot:
    if forecast_date is None:
        return await provider.fetch(latitude, longitude)
    if not callable(fetch_for_date := getattr(provider, "fetch_for_date", None)):
        msg = f"{type(provider).__name__} does not support target forecast dates"
        raise UnsupportedForecastDateError(msg)
    return await fetch_for_date(latitude, longitude, forecast_date)


async def _call_logged(
    name: str, provider: WeatherContextProvider, latitude: float, longitude: float, forecast_date: pendulum.Date | None
) -> WeatherContextSnapshot:
    started = time.monotonic()
    _LOGGER.info("Weather API call started provider=%s", name)
    try:
        snapshot = await fetch_weather_context(provider, latitude, longitude, forecast_date)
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
            msg = "At least one weather context provider is required"
            raise ValueError(msg)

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

    async def fetch_for_date(
        self, latitude: float, longitude: float, forecast_date: pendulum.Date
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)

    async def fetch_all(
        self, latitude: float, longitude: float, *, forecast_date: pendulum.Date | None = None
    ) -> tuple[WeatherContextSnapshot, ...]:
        snapshots = [await self.fetch(latitude, longitude, forecast_date=forecast_date)]
        for name, provider in self.supplements:
            with suppress(WeatherContextError, ValueError):
                snapshots.append(await _call_logged(name, provider, latitude, longitude, forecast_date))
        return tuple(snapshots)


from .open_meteo import OpenMeteoProvider  # noqa: E402
from .qweather import QWeatherJWTAuthenticator, QWeatherProvider  # noqa: E402


def build_weather_provider(
    name: str,
    settings: Settings,
    client: httpx.AsyncClient,
    output_language: str = "en",
    *,
    jma_office_code: str | None = None,
) -> WeatherContextProvider:
    if name == WeatherProviderName.QWEATHER:
        if not (
            settings.qweather_project_id
            and settings.qweather_credential_id
            and settings.qweather_private_key
            and settings.qweather_base_url
        ):
            msg = "QWeather provider requires project, credential, private key, and API host settings"
            raise ValueError(msg)
        auth = QWeatherJWTAuthenticator(
            project_id=settings.qweather_project_id,
            credential_id=settings.qweather_credential_id,
            private_key_base64=settings.qweather_private_key,
            lifetime_seconds=settings.qweather_jwt_lifetime_seconds,
        )
        return QWeatherProvider(
            client, authenticator=auth, base_url=settings.qweather_base_url, output_language=output_language
        )
    if name == WeatherProviderName.OPEN_METEO:
        return OpenMeteoProvider(client, api_key=settings.open_meteo_api_key)
    if name == WeatherProviderName.NEA_SINGAPORE:
        return NEASingaporeNowcastProvider(client, api_key=settings.nea_api_key)
    if name == WeatherProviderName.JMA_JAPAN:
        if jma_office_code is None:
            msg = "JMA provider requires locations.json jma_office_code"
            raise ValueError(msg)
        return JMAJapanForecastProvider(client, office_code=jma_office_code)
    msg = f"Unsupported weather provider: {name}"
    raise ValueError(msg)


def weather_context_provider(
    settings: Settings, client: httpx.AsyncClient, location: ResolvedLocation
) -> CapabilityProviderSet:
    from weather_briefing.config import weather_providers_for  # noqa: PLC0415

    names = weather_providers_for(location, settings.weather_providers)
    if (
        settings.weather_providers is not None
        and WeatherProviderName.NEA_SINGAPORE in settings.weather_providers
        and WeatherProviderName.NEA_SINGAPORE not in names
    ):
        _ROOT_LOGGER.warning(
            "Skipping explicit NEA provider reason=%s",
            "missing-country-code" if location.country_code is None else "known-non-singapore-country",
        )
    jma_ok = location.jma_office_code is not None and location.country_code in {None, "JP"}
    if settings.weather_providers is not None and WeatherProviderName.JMA_JAPAN in names and not jma_ok:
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
    qw_ready = all(
        (
            settings.qweather_project_id,
            settings.qweather_credential_id,
            settings.qweather_private_key,
            settings.qweather_base_url,
        )
    )

    def build(n: str) -> WeatherContextProvider:
        return build_weather_provider(
            n, settings, client, location.summary_language, jma_office_code=location.jma_office_code
        )

    main_pairs: list[tuple[str, WeatherContextProvider]] = []
    for name in main_names:
        if name == WeatherProviderName.QWEATHER and not qw_ready:
            if settings.weather_providers is not None:
                msg = "Explicit QWeather provider is missing JWT configuration"
                raise ValueError(msg)
            continue
        main_pairs.append((name, build(name)))
    if not main_pairs:
        msg = "No configured weather provider is available"
        raise ValueError(msg)
    supp_pairs = tuple((n, build(n)) for n in supp_names)
    _ROOT_LOGGER.info("Weather provider order providers=%s", ",".join(n for n, _ in (*main_pairs, *supp_pairs)))
    aq = AQICNProvider(client, token=settings.aqicn_api_token) if settings.aqicn_api_token else None
    return CapabilityProviderSet(weather_providers=tuple(main_pairs), air_quality=aq, supplements=supp_pairs)
