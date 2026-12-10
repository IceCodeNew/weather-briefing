from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from weather_briefing.models import LOCAL_WEATHER_CAPABILITY_PROVIDERS, ResolvedLocation, WeatherProviderName

from .core import (
    POLLEN_TYPES,
    AirQualityError,
    CapabilityProviderSet,
    UnsupportedForecastDateError,
    WeatherContextError,
    WeatherContextProvider,
    _val_fail,
    air_quality_to_document,
    allergen_guidance,
    allergen_to_document,
    health_guidance,
    snapshot_to_documents,
    validate_weather_provider_order,
    weather_providers_for,
)
from .open_meteo import OPEN_METEO_AIR_QUALITY_BASE_URL, OPEN_METEO_WEATHER_BASE_URL, OpenMeteoProvider
from .qweather import QWeatherJWTAuthenticator, QWeatherProvider
from .regional import (
    AQICN_BASE_URL,
    JMA_FORECAST_BASE_URL,
    NEA_BASE_URL,
    AQICNProvider,
    JMAJapanForecastProvider,
    NEASingaporeNowcastProvider,
)

if TYPE_CHECKING:
    import httpx

_ROOT_LOGGER = logging.getLogger("weather_briefing")


def weather_context_provider(  # noqa: C901, PLR0913
    client: httpx.AsyncClient,
    location: ResolvedLocation,
    *,
    configured_providers: tuple[str, ...] | None = None,
    default_timezone: str | None = None,
    qweather_credentials: tuple[str, str, str, int, str] | None = None,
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

    def build(n: str) -> WeatherContextProvider:
        if n == WeatherProviderName.QWEATHER:
            if qweather_credentials is None:
                _val_fail("Explicit QWeather provider is missing JWT configuration")
            proj, cred, key, ttl, base = qweather_credentials
            auth = QWeatherJWTAuthenticator(
                project_id=proj, credential_id=cred, private_key_base64=key, lifetime_seconds=ttl
            )
            return QWeatherProvider(
                client,
                authenticator=auth,
                base_url=base,
                output_language=location.summary_language,
                location_timezone=location.timezone or default_timezone,
            )
        if n == WeatherProviderName.OPEN_METEO:
            return OpenMeteoProvider(client, api_key=open_meteo_api_key)
        if n == WeatherProviderName.NEA_SINGAPORE:
            return NEASingaporeNowcastProvider(client, api_key=nea_api_key)
        if n == WeatherProviderName.JMA_JAPAN:
            if location.jma_office_code is None:
                _val_fail("JMA provider requires locations.json jma_office_code")
            return JMAJapanForecastProvider(client, office_code=location.jma_office_code)
        msg = f"Unsupported weather provider: {n}"
        raise ValueError(msg)

    main_pairs: list[tuple[str, WeatherContextProvider]] = []
    for name in main_names:
        if name == WeatherProviderName.QWEATHER and qweather_credentials is None and configured_providers is None:
            continue
        main_pairs.append((name, build(name)))
    if not main_pairs:
        _val_fail("No configured weather provider is available")
    supp_pairs = tuple((n, build(n)) for n in supp_names)
    _ROOT_LOGGER.info("Weather provider order providers=%s", ",".join(n for n, _ in (*main_pairs, *supp_pairs)))
    aq = AQICNProvider(client, token=aqicn_api_token) if aqicn_api_token else None
    return CapabilityProviderSet(weather_providers=tuple(main_pairs), air_quality=aq, supplements=supp_pairs)


__all__ = [
    "AQICN_BASE_URL",
    "JMA_FORECAST_BASE_URL",
    "NEA_BASE_URL",
    "OPEN_METEO_AIR_QUALITY_BASE_URL",
    "OPEN_METEO_WEATHER_BASE_URL",
    "POLLEN_TYPES",
    "AQICNProvider",
    "AirQualityError",
    "CapabilityProviderSet",
    "JMAJapanForecastProvider",
    "NEASingaporeNowcastProvider",
    "OpenMeteoProvider",
    "QWeatherJWTAuthenticator",
    "QWeatherProvider",
    "UnsupportedForecastDateError",
    "WeatherContextError",
    "WeatherContextProvider",
    "air_quality_to_document",
    "allergen_guidance",
    "allergen_to_document",
    "health_guidance",
    "snapshot_to_documents",
    "validate_weather_provider_order",
    "weather_context_provider",
    "weather_providers_for",
]
