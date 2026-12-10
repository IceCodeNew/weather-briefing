from __future__ import annotations

from math import isfinite
from typing import TYPE_CHECKING, Protocol

import httpx

from weather_briefing.api_client import api_call_extensions
from weather_briefing.data.service_endpoints import AQICN_BASE_URL
from weather_briefing.languages import localized_labels
from weather_briefing.localization import localization_table
from weather_briefing.models import AirQualitySnapshot, AirQualityTimeKind, AllergenSnapshot, SourceDocument
from weather_briefing.time_utils import parse_datetime_with_default_timezone

if TYPE_CHECKING:
    import pendulum

_AQ_LABELS = localization_table("air_quality")
_ALLERGEN_LABELS = localization_table("allergen")

_AQI_BANDS: tuple[tuple[int | None, str, str], ...] = (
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

POLLEN_TYPES: tuple[tuple[str, str], ...] = (
    ("alder", "Alder"),
    ("birch", "Birch"),
    ("grass", "Grass"),
    ("mugwort", "Mugwort"),
    ("olive", "Olive"),
    ("ragweed", "Ragweed"),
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


class AirQualityError(RuntimeError):
    pass


class AirQualityProvider(Protocol):
    async def fetch(self, latitude: float, longitude: float, timezone: str) -> AirQualitySnapshot: ...


def health_guidance(aqi: int) -> tuple[str, str]:
    for maximum, category, guidance in _AQI_BANDS:
        if maximum is None or aqi <= maximum:
            return category, guidance
    return _AQI_BANDS[-1][1], _AQI_BANDS[-1][2]  # pragma: no cover - unbounded final band


def allergen_guidance(concentration: float) -> tuple[str, str]:
    if not isfinite(concentration) or concentration < 0:
        msg = "Pollen concentration must be finite and non-negative"
        raise ValueError(msg)
    for maximum, category, guidance in _ALLERGEN_BANDS:
        if maximum is None or concentration <= maximum:
            return category, guidance
    return _ALLERGEN_BANDS[-1][1], _ALLERGEN_BANDS[-1][2]  # pragma: no cover - unbounded final band


class AQICNProvider:
    def __init__(self, client: httpx.AsyncClient, *, token: str, base_url: str = AQICN_BASE_URL) -> None:
        self._client = client
        self._token = token
        self._base_url = base_url.rstrip("/")

    async def fetch(self, latitude: float, longitude: float, timezone: str) -> AirQualitySnapshot:
        try:
            response = await self._client.get(
                f"{self._base_url}/feed/geo:{latitude};{longitude}/",
                params={"token": self._token},
                extensions=api_call_extensions("aqicn", "air-quality"),
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("status") != "ok":
                msg = "AQICN returned a non-success status"
                raise AirQualityError(msg)  # noqa: TRY301
            data = payload["data"]
            aqi = int(data["aqi"])
            pm25_val = data.get("iaqi", {}).get("pm25", {}).get("v")
            pm25_aqi = round(float(pm25_val)) if pm25_val is not None else None
            city = data["city"]
            observed_at = _aqicn_observed_at(data.get("time"), timezone)
        except AirQualityError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError):
            msg = "AQICN request or response validation failed"
            raise AirQualityError(msg) from None
        category, guidance = health_guidance(aqi)
        return AirQualitySnapshot(
            source_id="air-quality:aqicn",
            source_name=str(city.get("name", "AQICN")),
            source_url=str(city["url"]),
            effective_at=observed_at,
            time_kind=AirQualityTimeKind.OBSERVATION,
            aqi=aqi,
            aqi_display=str(aqi),
            aqi_standard="US EPA",
            pm25_aqi=pm25_aqi,
            pm25_concentration=None,
            pm25_unit=None,
            category=category,
            health_guidance=guidance,
            output_language="en",
        )


def _aqicn_observed_at(value: object, fallback_tz: str) -> pendulum.DateTime | None:
    if not isinstance(value, dict):
        return None
    time_value = value.get("iso") or value.get("s")
    if not isinstance(time_value, str) or not time_value.strip():
        return None
    tz = value.get("tz")
    default_tz = tz.strip() if isinstance(tz, str) and tz.strip() else fallback_tz
    return parse_datetime_with_default_timezone(time_value, default_tz, context="AQICN observation time")


def air_quality_to_document(snapshot: AirQualitySnapshot) -> SourceDocument:
    labels = localized_labels(snapshot.output_language, _AQ_LABELS)
    effective = (
        snapshot.effective_at.to_iso8601_string() if snapshot.effective_at is not None else labels["unavailable"]
    )
    time_label = (
        labels["forecast_time"] if snapshot.time_kind is AirQualityTimeKind.FORECAST else labels["observation_time"]
    )
    conc = (
        f"{snapshot.pm25_concentration:g} {snapshot.pm25_unit}"
        if snapshot.pm25_concentration is not None and snapshot.pm25_unit
        else labels["unavailable"]
    )
    pm25_aqi = labels["unavailable"] if snapshot.pm25_aqi is None else f"{snapshot.pm25_aqi:g}"
    aqi = labels["aqi"].format(aqi=snapshot.aqi_display, standard=snapshot.aqi_standard, category=snapshot.category)
    pm25_idx = labels["pm25_aqi"].format(value=pm25_aqi, standard=snapshot.aqi_standard)
    pm25 = labels["pm25"].format(concentration=conc)
    health = labels["health"].format(guidance=snapshot.health_guidance)
    return SourceDocument(
        id=snapshot.source_id,
        name=snapshot.source_name,
        url=snapshot.source_url,
        content="\n".join((f"{time_label}{labels['separator']}{effective}", aqi, pm25_idx, pm25, health)),
        language=snapshot.output_language,
        history_summary=(
            f"{time_label}{labels['separator']}{effective}\n"
            f"{labels['aqi_summary'].format(aqi=snapshot.aqi_display, category=snapshot.category)}\n"
            f"{labels['pm25_summary'].format(value=pm25_aqi, concentration=conc)}"
        ),
        history_value="\n".join(
            (labels["time_kind"].format(kind=labels[snapshot.time_kind.value]), aqi, pm25_idx, pm25, health)
        ),
    )


def allergen_to_document(snapshot: AllergenSnapshot) -> SourceDocument:
    labels = localized_labels(snapshot.output_language, _ALLERGEN_LABELS)
    sep = labels["separator"]
    observed = snapshot.observed_at.to_iso8601_string() if snapshot.observed_at is not None else labels["unavailable"]
    levels = (
        "\n".join(
            labels["level"].format(name=lv.name, concentration=lv.concentration, category=lv.category)
            for lv in snapshot.levels
        )
        or labels["unavailable"]
    )
    body_tail = (
        f"{labels['allergens']}{sep}\n{levels}\n"
        f"{labels['overall']}{sep}{snapshot.overall_category}\n"
        f"{labels['health']}{sep}{snapshot.health_guidance}"
    )
    return SourceDocument(
        id=snapshot.source_id,
        name=snapshot.source_name,
        url=snapshot.source_url,
        has_allergen_information=True,
        language=snapshot.output_language,
        content=f"{labels['observed_at']}{sep}{observed}\n{body_tail}",
        history_summary=(
            f"{labels['observed_at']}{sep}{observed}\n"
            f"{labels['count']}{sep}{len(snapshot.levels)}\n"
            f"{labels['overall']}{sep}{snapshot.overall_category}"
        ),
        history_value=body_tail,
    )
