from __future__ import annotations

import logging
import time
from contextlib import suppress
from dataclasses import dataclass, replace
from math import isfinite
from typing import TYPE_CHECKING, Protocol, TypeGuard

import httpx

from weather_briefing.languages import localized_labels
from weather_briefing.localization import localization_table
from weather_briefing.models import SourceDocument, WeatherContextSnapshot
from weather_briefing.registries import LOCAL_WEATHER_CAPABILITY_PROVIDERS, WeatherProviderName
from weather_briefing.time_utils import datetime_timezone_specifier

from .supplements import (
    AirQualityError,
    AirQualityProvider,
    AQICNProvider,
    air_quality_to_document,
    allergen_to_document,
)

if TYPE_CHECKING:
    import pendulum

    from weather_briefing.config import Settings
    from weather_briefing.models import ResolvedLocation

_LOGGER = logging.getLogger("weather_briefing.weather_context")
_ROOT_LOGGER = logging.getLogger("weather_briefing")
_WEATHER_DOC_LABELS = localization_table("weather_document")


class WeatherContextError(RuntimeError):
    pass


class UnsupportedForecastDateError(WeatherContextError):
    pass


class RegionalWeatherProviderError(WeatherContextError):
    pass


class WeatherContextProvider(Protocol):
    async def fetch(self, latitude: float, longitude: float) -> WeatherContextSnapshot: ...


async def fetch_weather_context(
    provider: WeatherContextProvider,
    latitude: float,
    longitude: float,
    forecast_date: pendulum.Date | None,
) -> WeatherContextSnapshot:
    if forecast_date is None:
        return await provider.fetch(latitude, longitude)
    fetch_for_date = getattr(provider, "fetch_for_date", None)
    if not callable(fetch_for_date):
        msg = f"{type(provider).__name__} does not support target forecast dates"
        raise UnsupportedForecastDateError(msg)
    return await fetch_for_date(latitude, longitude, forecast_date)


class LoggedWeatherContextProvider:
    def __init__(self, name: str, provider: WeatherContextProvider) -> None:
        self._name = name
        self._provider = provider

    async def fetch(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        started = time.monotonic()
        _LOGGER.info("Weather API call started provider=%s", self._name)
        try:
            snapshot = await fetch_weather_context(self._provider, latitude, longitude, forecast_date)
        except UnsupportedForecastDateError:
            with suppress(Exception):
                _LOGGER.info(
                    "Weather API call skipped provider=%s duration_ms=%d forecast_date=%s "
                    "reason=unsupported-forecast-date",
                    self._name,
                    round((time.monotonic() - started) * 1000),
                    forecast_date,
                )
            raise
        except Exception as exc:
            _LOGGER.warning(
                "Weather API call failed provider=%s duration_ms=%d reason=%s",
                self._name,
                round((time.monotonic() - started) * 1000),
                type(exc).__name__,
            )
            raise
        _LOGGER.info(
            "Weather API call succeeded provider=%s duration_ms=%d source_id=%s observed_at=%s",
            self._name,
            round((time.monotonic() - started) * 1000),
            snapshot.source_id,
            snapshot.observed_at.to_iso8601_string(),
        )
        return snapshot

    async def fetch_for_date(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)


class FallbackWeatherContextProvider:
    def __init__(self, *providers: WeatherContextProvider) -> None:
        if not providers:
            msg = "At least one weather context provider is required"
            raise ValueError(msg)
        self._providers = providers

    async def fetch(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        for provider in self._providers[:-1]:
            try:
                return await fetch_weather_context(provider, latitude, longitude, forecast_date)
            except WeatherContextError:
                continue
        return await fetch_weather_context(self._providers[-1], latitude, longitude, forecast_date)

    async def fetch_for_date(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)


@dataclass(frozen=True, slots=True)
class CapabilityProviderSet:
    weather: WeatherContextProvider
    air_quality: AirQualityProvider | None = None
    supplements: tuple[WeatherContextProvider, ...] = ()

    async def fetch(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> WeatherContextSnapshot:
        snapshot = await fetch_weather_context(self.weather, latitude, longitude, forecast_date)
        if snapshot.air_quality is not None or forecast_date is not None:
            return snapshot
        if self.air_quality is None:
            msg = "Weather source did not provide air quality; configure AQICN_API_TOKEN"
            raise WeatherContextError(msg)
        try:
            aq = await self.air_quality.fetch(
                latitude,
                longitude,
                datetime_timezone_specifier(snapshot.observed_at, context="Weather snapshot time"),
            )
        except AirQualityError:
            msg = "Weather source did not provide air quality and AQICN fallback failed"
            raise WeatherContextError(msg) from None
        return replace(snapshot, air_quality=aq)

    async def fetch_for_date(
        self,
        latitude: float,
        longitude: float,
        forecast_date: pendulum.Date,
    ) -> WeatherContextSnapshot:
        return await self.fetch(latitude, longitude, forecast_date=forecast_date)

    async def fetch_all(
        self,
        latitude: float,
        longitude: float,
        *,
        forecast_date: pendulum.Date | None = None,
    ) -> tuple[WeatherContextSnapshot, ...]:
        snapshots = [await self.fetch(latitude, longitude, forecast_date=forecast_date)]
        for provider in self.supplements:
            with suppress(WeatherContextError, ValueError):
                snapshots.append(await fetch_weather_context(provider, latitude, longitude, forecast_date))
        return tuple(snapshots)


def snapshot_to_documents(snapshot: WeatherContextSnapshot) -> tuple[SourceDocument, ...]:
    labels = localized_labels(snapshot.output_language, _WEATHER_DOC_LABELS)
    weather = "\n".join(f"- {item}" for item in snapshot.weather_forecast)
    lifestyle = "\n".join(f"- {item}" for item in snapshot.lifestyle_advice) or labels["unavailable"]
    summary = snapshot.weather_forecast[0] if snapshot.weather_forecast else labels["unavailable"]
    sep, sec = labels["separator"], labels["section_separator"]
    history_value = f"{labels['forecast']}{sec}\n{weather}\n{labels['lifestyle']}{sec}\n{lifestyle}"
    docs = [
        SourceDocument(
            id=snapshot.source_id,
            name=snapshot.source_name,
            url=snapshot.source_url,
            has_allergen_information=snapshot.allergen_advice_available,
            content=f"{labels['updated_at']}{sep}{snapshot.observed_at.to_iso8601_string()}\n{history_value}",
            language=snapshot.output_language,
            history_summary=(
                f"{labels['updated_at']}{sep}{snapshot.observed_at.to_iso8601_string()}\n"
                f"{labels['summary']}{sep}{summary}\n"
                f"{labels['lifestyle_count']}{sep}{len(snapshot.lifestyle_advice)}"
            ),
            history_value=history_value,
        )
    ]
    if snapshot.air_quality is not None:
        docs.append(air_quality_to_document(snapshot.air_quality))
    if snapshot.allergen is not None:
        docs.append(allergen_to_document(snapshot.allergen))
    return tuple(docs)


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


def _is_string_keyed_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(k, str) for k in value)


def _qweather_configured(settings: Settings) -> bool:
    return all(
        (
            settings.qweather_project_id,
            settings.qweather_credential_id,
            settings.qweather_private_key,
            settings.qweather_base_url,
        )
    )


def build_weather_provider(
    name: str,
    settings: Settings,
    client: httpx.AsyncClient,
    output_language: str = "en",
    *,
    jma_office_code: str | None = None,
) -> WeatherContextProvider:
    from .open_meteo import OpenMeteoProvider  # noqa: PLC0415
    from .qweather import QWeatherJWTAuthenticator, QWeatherProvider  # noqa: PLC0415
    from .regional import JMAJapanForecastProvider, NEASingaporeNowcastProvider  # noqa: PLC0415

    if name == WeatherProviderName.QWEATHER:
        if not (
            settings.qweather_project_id
            and settings.qweather_credential_id
            and settings.qweather_private_key
            and settings.qweather_base_url
        ):
            msg = "QWeather provider requires project, credential, private key, and API host settings"
            raise ValueError(msg)
        return QWeatherProvider(
            client,
            authenticator=QWeatherJWTAuthenticator(
                project_id=settings.qweather_project_id,
                credential_id=settings.qweather_credential_id,
                private_key_base64=settings.qweather_private_key,
                lifetime_seconds=settings.qweather_jwt_lifetime_seconds,
            ),
            base_url=settings.qweather_base_url,
            output_language=output_language,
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
    settings: Settings,
    client: httpx.AsyncClient,
    location: ResolvedLocation,
) -> CapabilityProviderSet:
    from weather_briefing.config import weather_providers_for  # noqa: PLC0415

    names = weather_providers_for(location, settings.weather_providers)
    if (
        settings.weather_providers is not None
        and WeatherProviderName.NEA_SINGAPORE in settings.weather_providers
        and WeatherProviderName.NEA_SINGAPORE not in names
    ):
        reason = "missing-country-code" if location.country_code is None else "known-non-singapore-country"
        _ROOT_LOGGER.warning("Skipping explicit NEA provider reason=%s", reason)
    jma_ok = location.jma_office_code is not None and location.country_code in {None, "JP"}
    if settings.weather_providers is not None and WeatherProviderName.JMA_JAPAN in names and not jma_ok:
        reason = "missing-jma-office-code" if location.jma_office_code is None else "known-non-japan-country"
        _ROOT_LOGGER.warning("Skipping explicit JMA provider reason=%s", reason)
    main_names = [n for n in names if n not in LOCAL_WEATHER_CAPABILITY_PROVIDERS]
    supp_names = [
        n for n in names if n in LOCAL_WEATHER_CAPABILITY_PROVIDERS and (n != WeatherProviderName.JMA_JAPAN or jma_ok)
    ]
    if not main_names:
        main_names, supp_names = supp_names, []
    providers: list[WeatherContextProvider] = []
    for name in main_names:
        if name == WeatherProviderName.QWEATHER and not _qweather_configured(settings):
            if settings.weather_providers is not None:
                msg = "Explicit QWeather provider is missing JWT configuration"
                raise ValueError(msg)
            continue
        providers.append(
            LoggedWeatherContextProvider(
                name,
                build_weather_provider(
                    name,
                    settings,
                    client,
                    location.summary_language,
                    jma_office_code=location.jma_office_code,
                ),
            )
        )
    if not providers:
        msg = "No configured weather provider is available"
        raise ValueError(msg)
    supplements = tuple(
        LoggedWeatherContextProvider(
            name,
            build_weather_provider(
                name,
                settings,
                client,
                location.summary_language,
                jma_office_code=location.jma_office_code,
            ),
        )
        for name in supp_names
    )
    _ROOT_LOGGER.info(
        "Weather provider order providers=%s",
        ",".join(
            n for n in (*main_names, *supp_names) if n != WeatherProviderName.QWEATHER or _qweather_configured(settings)
        ),
    )
    primary: WeatherContextProvider = (
        providers[0] if len(providers) == 1 else FallbackWeatherContextProvider(*providers)
    )
    aq = AQICNProvider(client, token=settings.aqicn_api_token) if settings.aqicn_api_token else None
    return CapabilityProviderSet(weather=primary, air_quality=aq, supplements=supplements)
