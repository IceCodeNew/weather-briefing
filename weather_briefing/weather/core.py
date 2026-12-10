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
    ResolvedLocation,
    SourceDocument,
    WeatherContextSnapshot,
    WeatherProviderName,
)
from weather_briefing.time_utils import datetime_timezone_specifier, parse_datetime_with_default_timezone

if TYPE_CHECKING:
    from collections.abc import Awaitable

_LOGGER = logging.getLogger("weather_briefing.weather_context")
_WEATHER_DOC_LABELS = localization_table("weather_document")
_AQ_LABELS = localization_table("air_quality")
_ALLERGEN_LABELS = localization_table("allergen")

_DEFAULT_WEATHER_PROVIDERS: dict[str, tuple[str, ...]] = {
    "mainland_china": (WeatherProviderName.QWEATHER, WeatherProviderName.OPEN_METEO),
    "SG": (WeatherProviderName.OPEN_METEO, WeatherProviderName.NEA_SINGAPORE),
    "JP": (WeatherProviderName.OPEN_METEO, WeatherProviderName.JMA_JAPAN),
    "other": (WeatherProviderName.OPEN_METEO,),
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


class AirQualityFallbackProvider(Protocol):
    def fetch(self, latitude: float, longitude: float, timezone: str) -> Awaitable[AirQualitySnapshot]: ...


def _fail(msg: str) -> NoReturn:
    raise WeatherContextError(msg) from None


def _resp_fail(msg: str) -> NoReturn:
    raise _RespError(msg)


def _val_fail(msg: str) -> NoReturn:
    raise ValueError(msg) from None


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


def _log_optional_failure(provider: str, operation: str, exc: Exception) -> None:
    reason = str(exc) if isinstance(exc, _RespError) else _safe_provider_error(exc)
    _LOGGER.warning("Weather API optional call failed provider=%s operation=%s reason=%s", provider, operation, reason)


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
        ms = round((time.monotonic() - started) * 1000)
        with suppress(Exception):
            _LOGGER.info(
                "Weather API call skipped provider=%s duration_ms=%d forecast_date=%s reason=unsupported-forecast-date",
                name,
                ms,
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
    air_quality: AirQualityFallbackProvider | None = None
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
