from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from .i18n import normalize_language_tag

if TYPE_CHECKING:
    from collections.abc import Mapping

    import pendulum


class WeatherProviderName(StrEnum):
    QWEATHER = "qweather"
    OPEN_METEO = "open-meteo"
    NEA_SINGAPORE = "nea-sg"
    JMA_JAPAN = "jma-jp"


class ServiceStatusProviderName(StrEnum):
    DEEPSEEK = "deepseek"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    KIMI = "kimi"


class PublisherName(StrEnum):
    BARK = "bark"
    STDOUT = "stdout"
    TELEGRAM = "telegram"


LOCAL_WEATHER_CAPABILITY_PROVIDERS = frozenset({WeatherProviderName.NEA_SINGAPORE, WeatherProviderName.JMA_JAPAN})


def normalize_jma_office_code(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = "JMA office code must contain six digits (ASCII)"
        raise ValueError(msg)  # noqa: TRY004
    normalized = value.strip()
    if len(normalized) != 6 or not normalized.isascii() or not normalized.isdigit():  # noqa: PLR2004
        msg = "JMA office code must contain six digits (ASCII)"
        raise ValueError(msg)
    return normalized


@dataclass(frozen=True, slots=True)
class FeedConfig:
    id: str
    name: str
    url: str
    verbatim_title_patterns: tuple[str, ...] = ()
    forecast_title_patterns: tuple[str, ...] = ()
    content_remove_selectors: tuple[str, ...] = ()
    content_remove_patterns: tuple[str, ...] = ()
    location_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LocationSpec:
    id: str
    name: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    summary_language: str = "en"
    jma_office_code: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary_language", normalize_language_tag(self.summary_language))
        object.__setattr__(self, "jma_office_code", normalize_jma_office_code(self.jma_office_code))


@dataclass(frozen=True, slots=True)
class ResolvedLocation:
    id: str
    name: str
    latitude: float
    longitude: float
    country_code: str | None
    administrative_area: str | None
    timezone: str | None
    is_mainland_china: bool
    matched_name: str | None = None
    precision_reduced: bool = False
    summary_language: str = "en"
    jma_office_code: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "summary_language", normalize_language_tag(self.summary_language))
        object.__setattr__(self, "jma_office_code", normalize_jma_office_code(self.jma_office_code))


@dataclass(frozen=True, slots=True)
class LocationResolution:
    location: ResolvedLocation
    from_cache: bool


@dataclass(frozen=True, slots=True)
class Article:
    id: str
    source_id: str
    source_name: str
    title: str
    url: str
    published_at: pendulum.DateTime
    content: str
    is_verbatim: bool = False


@dataclass(frozen=True, slots=True)
class SourceDocument:
    id: str
    name: str
    url: str
    content: str
    language: str = "zh-CN"
    has_allergen_information: bool = False
    history_summary: str | None = None
    history_value: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "language", normalize_language_tag(self.language))


@dataclass(frozen=True, slots=True)
class BriefingRecord:
    kind: str
    body: str
    published_at: pendulum.DateTime
    notification_payload: Mapping[str, object] | None = None


class ServiceSurface(StrEnum):
    WEB = "web"
    API = "api"
    OTHER = "other"


@dataclass(frozen=True, slots=True)
class ServiceStatusMessage:
    incident_id: str
    revision_id: str
    title: str
    status: str
    body: str
    url: str
    published_at: pendulum.DateTime
    surfaces: tuple[ServiceSurface, ...]


@dataclass(frozen=True, slots=True)
class ServiceStatusSnapshot:
    source_id: str
    source_name: str
    source_url: str
    observed_at: pendulum.DateTime
    messages: tuple[ServiceStatusMessage, ...]


class AirQualityTimeKind(StrEnum):
    OBSERVATION = "observation"
    FORECAST = "forecast"


@dataclass(frozen=True, slots=True)
class AirQualitySnapshot:
    source_id: str
    source_name: str
    source_url: str
    effective_at: pendulum.DateTime | None
    time_kind: AirQualityTimeKind
    aqi: float
    aqi_display: str
    aqi_standard: str
    pm25_aqi: float | None
    pm25_concentration: float | None
    pm25_unit: str | None
    category: str
    health_guidance: str
    output_language: str = "zh-CN"


@dataclass(frozen=True, slots=True)
class AllergenLevel:
    name: str
    category: str
    concentration: float


@dataclass(frozen=True, slots=True)
class AllergenSnapshot:
    source_id: str
    source_name: str
    source_url: str
    observed_at: pendulum.DateTime | None
    levels: tuple[AllergenLevel, ...]
    overall_category: str
    health_guidance: str
    output_language: str = "zh-CN"


@dataclass(frozen=True, slots=True)
class WeatherContextSnapshot:
    source_id: str
    source_name: str
    source_url: str
    observed_at: pendulum.DateTime
    weather_forecast: tuple[str, ...]
    lifestyle_advice: tuple[str, ...] = ()
    air_quality: AirQualitySnapshot | None = None
    allergen: AllergenSnapshot | None = None
    allergen_advice_available: bool = False
    output_language: str = "zh-CN"


@dataclass(frozen=True, slots=True)
class WeatherWarning:
    id: str
    title: str
    status: str
    detail: str
    source_ids: tuple[str, ...]
    last_confirmed_at: pendulum.DateTime


@dataclass(frozen=True, slots=True)
class Conclusion:
    text: str
    source_ids: tuple[str, ...]


class AdviceTopic(StrEnum):
    CLOTHING = "clothing"
    DEHUMIDIFICATION = "dehumidification"
    EXERCISE = "exercise"
    MASK = "mask"
    ALLERGEN = "allergen"


@dataclass(frozen=True, slots=True)
class Advice:
    topic: AdviceTopic
    text: str
    source_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class BriefingResult:
    headline: str
    headline_source_ids: tuple[str, ...]
    conclusions: tuple[Conclusion, ...]
    active_warnings: tuple[WeatherWarning, ...] = ()
    resolved_warning_ids: tuple[str, ...] = ()
    advice: tuple[Advice, ...] = ()
    disaster_tracking: tuple[Conclusion, ...] = ()
    output_language: str = "en"
    raw_payload: dict[str, object] = field(default_factory=dict, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "output_language", normalize_language_tag(self.output_language))


@dataclass(frozen=True, slots=True)
class RenderedMessage:
    body: str
    visible_length: int
    title: str | None = None


class RenderedTextDiagnostics(Protocol):
    def rendered_text_logging_enabled(self) -> bool: ...
