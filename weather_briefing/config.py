from __future__ import annotations

import json
import math
import os
import re
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

import pendulum
from any_llm import AnyLLM
from apscheduler.triggers.cron import CronTrigger
from soupsieve import SelectorSyntaxError
from soupsieve import compile as compile_selector

from .data.service_endpoints import BARK_BASE_URL
from .delivery import BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS, BARK_MAX_MESSAGE_LENGTH
from .languages import normalize_language_tag
from .llm import UNSUPPORTED_DEFAULT_HEADER_PROVIDERS, UNSUPPORTED_JSON_OBJECT_PROVIDERS
from .models import FeedConfig, LocationSpec, ResolvedLocation, normalize_jma_office_code
from .registries import (
    LOCAL_WEATHER_CAPABILITY_PROVIDERS,
    PublisherName,
    ServiceStatusProviderName,
    WeatherProviderName,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_HEADER_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_SERVICE_STATUS_LANGUAGES = frozenset({"en", "ja", "zh-CN"})
_DEFAULT_LLM_MAX_OUTPUT_TOKENS = 8192
_DEFAULT_WEATHER_PROVIDERS: dict[str, tuple[str, ...]] = {
    "mainland_china": (WeatherProviderName.QWEATHER, WeatherProviderName.OPEN_METEO),
    "SG": (WeatherProviderName.OPEN_METEO, WeatherProviderName.NEA_SINGAPORE),
    "JP": (WeatherProviderName.OPEN_METEO, WeatherProviderName.JMA_JAPAN),
    "other": (WeatherProviderName.OPEN_METEO,),
}


class ConfigurationError(ValueError):
    pass


class _JSONObject(list[tuple[str, object]]):
    pass


def _fail(msg: str, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise ConfigurationError(msg) from cause
    raise ConfigurationError(msg)


def clean_env(value: str | None) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":  # noqa: PLR2004
        return value[1:-1]
    return value


def _env(name: str, default: str = "") -> str:
    return clean_env(os.getenv(name, default)) or ""


def _opt_env(name: str) -> str | None:
    return clean_env(os.getenv(name)) or None


def _env_int(name: str, default: int, *, min_value: int | None = None, max_value: int | None = None) -> int:
    try:
        value = int(_env(name, str(default)))
    except ValueError as exc:
        _fail(f"{name} must be an integer", exc)
    if min_value == 1 and max_value is None and value <= 0:
        _fail(f"{name} must be greater than zero")
    if min_value is not None and max_value is not None and not min_value <= value <= max_value:
        if min_value == 1:
            _fail(f"{name} must be greater than zero" if value <= 0 else f"{name} cannot exceed {max_value}")
        _fail(f"{name} must be between {min_value} and {max_value}")
    return value


def _env_float(name: str, default: float, *, positive: bool = False) -> float:
    try:
        value = float(_env(name, str(default)))
    except ValueError as exc:
        _fail(f"{name} must be a number", exc)
    if positive and value <= 0:
        _fail(f"{name} must be greater than zero")
    return value


def _env_bool(name: str, *, default: bool) -> bool:
    value = _env(name, str(default)).strip().casefold()
    if value in {"1", "true", "yes"}:
        return True
    if value in {"0", "false", "no", ""}:
        return False
    _fail(f"{name} must be one of: true, false, 1, 0, yes, no")


def _env_cron(name: str, default: str, *, hour_only: bool) -> str:
    value = _env(name, default)
    if not value:
        _fail(f"{name} must not be empty")
    try:
        CronTrigger(hour=value) if hour_only else CronTrigger.from_crontab(value)
    except ValueError as exc:
        kind = "APScheduler hour expression" if hour_only else "five-field cron expression"
        _fail(f"{name} must be a valid {kind}", exc)
    return value


def _env_path(name: str, default: str) -> Path:
    value = _env(name, default)
    if not value:
        _fail(f"{name} must not be empty")
    return Path(value)


def state_path_from_env() -> Path:
    return _env_path("BRIEFING_STATE_PATH", "state/weather.sqlite3")


def _env_csv(  # noqa: PLR0913
    name: str,
    raw: str,
    allowed: frozenset[str],
    *,
    label: str,
    allow_empty: bool = False,
    reject_blank_entries: bool = True,
    reject_duplicates: bool = True,
) -> tuple[str, ...]:
    if not raw:
        if allow_empty:
            return ()
        _fail(f"{name} cannot be empty")
    items = tuple(part.strip() for part in raw.split(",") if reject_blank_entries or part.strip())
    if not items or not any(items):
        _fail(f"{name} cannot be empty")
    if reject_blank_entries and any(not item for item in items):
        _fail(f"{name} cannot contain empty entries")
    unsupported = sorted(set(items) - allowed)
    if unsupported:
        _fail(f"{name} contains unsupported {label}: {', '.join(unsupported)}")
    if reject_duplicates and len(items) != len(set(items)):
        _fail(f"{name} cannot contain duplicates")
    return items


def headers_from_env(name: str) -> Mapping[str, str]:
    configured = _opt_env(name)
    if not configured:
        return MappingProxyType({})
    try:
        payload = json.loads(configured, object_pairs_hook=_JSONObject)
    except json.JSONDecodeError as exc:
        _fail(f"{name} must be a valid JSON object", exc)
    if not isinstance(payload, _JSONObject):
        _fail(f"{name} must be a JSON object")
    headers: dict[str, str] = {}
    seen: set[str] = set()
    for header_name, header_value in payload:
        if _HEADER_NAME.fullmatch(header_name) is None:
            _fail(f"{name} contains an invalid HTTP header name")
        lowered = header_name.casefold()
        if lowered in seen:
            _fail(f"{name} contains duplicate HTTP header names")
        seen.add(lowered)
        if not isinstance(header_value, str):
            _fail(f"{name} header values must be strings")
        if not header_value.isascii():
            _fail(f"{name} header values must contain only ASCII characters")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in header_value):  # noqa: PLR2004
            _fail(f"{name} header values must not contain control characters")
        headers[header_name] = header_value
    return MappingProxyType(headers)


def _validate_weather_order(providers: tuple[str, ...]) -> None:
    seen_local = False
    for provider in providers:
        if provider in LOCAL_WEATHER_CAPABILITY_PROVIDERS:
            seen_local = True
        elif seen_local:
            _fail("WEATHER_PROVIDERS must place local capability providers after all primary providers")


def weather_providers_for(location: ResolvedLocation, configured: tuple[str, ...] | None) -> tuple[str, ...]:
    if configured is not None:
        _validate_weather_order(configured)
        if location.country_code != "SG" and WeatherProviderName.NEA_SINGAPORE in configured:
            available = tuple(p for p in configured if p != WeatherProviderName.NEA_SINGAPORE)
            if not available:
                _fail("nea-sg is only available for locations identified as Singapore")
            return available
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


def _json_array(path: Path, text: str) -> list[dict[str, Any]]:
    try:
        items = json.loads(text)
    except json.JSONDecodeError as exc:
        _fail(f"{path} must contain valid JSON", exc)
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        _fail(f"{path} must contain a JSON array of objects")
    return items


def _json_file(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"{path} must be readable", exc)
    return _json_array(path, text)


def _str_field(item: dict[str, Any], field: str, item_path: str, *, required: bool) -> str | None:
    value = item.get(field)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        _fail(f"{item_path}.{field} must be a non-empty string")
    return value.strip()


def _valid_coord(value: object, lo: float, hi: float) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value) and lo <= value <= hi


def load_locations(path: Path) -> tuple[LocationSpec, ...]:  # noqa: C901, PLR0912
    items = _json_file(path)
    if not items:
        _fail(f"Configure at least one location in {path}")
    locations: list[LocationSpec] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(items):
        item_path = f"{path}[{idx}]"
        loc_id = _str_field(item, "id", item_path, required=True)
        assert loc_id is not None  # noqa: S101
        name = _str_field(item, "name", item_path, required=False)
        if not loc_id.replace("-", "").replace("_", "").isalnum():
            _fail("Location id must use letters, numbers, '-' or '_'")
        if loc_id in seen_ids:
            _fail(f"Duplicate location id: {loc_id}")
        lat_raw, lon_raw = item.get("latitude"), item.get("longitude")
        if (lat_raw is None) != (lon_raw is None):
            _fail(f"Location {loc_id} must provide both latitude and longitude or neither")
        try:
            lat = float(lat_raw) if lat_raw is not None else None
            lon = float(lon_raw) if lon_raw is not None else None
        except (TypeError, ValueError) as exc:
            _fail(f"Location {loc_id} coordinates must be numbers", exc)
        if lat is not None and not -90 <= lat <= 90:  # noqa: PLR2004
            _fail(f"Location {loc_id} latitude is out of range")
        if lon is not None and not -180 <= lon <= 180:  # noqa: PLR2004
            _fail(f"Location {loc_id} longitude is out of range")
        if name is None and lat is None:
            _fail(f"Location {loc_id} must provide a name or coordinates")
        lang_raw = item.get("language", "en")
        if not isinstance(lang_raw, str):
            _fail(f"{item_path}.language must be a basic BCP 47-like language tag")
        try:
            lang = normalize_language_tag(lang_raw)
        except ValueError as exc:
            _fail(f"{item_path}.language must be a basic BCP 47-like language tag", exc)
        jma_raw = item.get("jma_office_code")
        if jma_raw is not None and not isinstance(jma_raw, str):
            _fail(f"{item_path}.jma_office_code must be a six-digit JMA office code")
        try:
            jma_code = normalize_jma_office_code(jma_raw)
        except ValueError as exc:
            _fail(f"{item_path}.jma_office_code must be a six-digit JMA office code", exc)
        locations.append(LocationSpec(loc_id, name, lat, lon, summary_language=lang, jma_office_code=jma_code))
        seen_ids.add(loc_id)
    return tuple(locations)


def backfill_location_fields(  # noqa: C901, PLR0912
    path: Path,
    configured: tuple[LocationSpec, ...],
    resolved: tuple[ResolvedLocation, ...],
) -> bool:
    by_id = {loc.id: loc for loc in resolved if not loc.precision_reduced}
    updates: dict[str, dict[str, str | float]] = {}
    for loc in configured:
        res = by_id.get(loc.id)
        if res is None:
            continue
        fields: dict[str, str | float] = {}
        if loc.name is None:
            if not isinstance(res.name, str) or not res.name.strip():
                _fail(f"Resolved name for location {loc.id} is invalid")
            fields["name"] = res.name.strip()
        if loc.latitude is None and loc.longitude is None:
            if not _valid_coord(res.latitude, -90, 90):
                _fail(f"Resolved latitude for location {loc.id} is invalid")
            if not _valid_coord(res.longitude, -180, 180):
                _fail(f"Resolved longitude for location {loc.id} is invalid")
            fields["latitude"], fields["longitude"] = res.latitude, res.longitude
        if fields:
            updates[loc.id] = fields
    if not updates:
        return False
    try:
        # Write in place so single-file Docker bind mounts keep their inode.
        with path.open("r+", encoding="utf-8") as fh:
            items = _json_array(path, fh.read())
            changed = False
            for item in items:
                loc_id = item.get("id")
                if not isinstance(loc_id, str) or loc_id not in updates:
                    continue
                fields = updates[loc_id]
                if "name" in fields and item.get("name") is None:
                    item["name"] = fields["name"]
                    changed = True
                if "latitude" in fields and item.get("latitude") is None and item.get("longitude") is None:
                    item["latitude"], item["longitude"] = fields["latitude"], fields["longitude"]
                    changed = True
            if not changed:
                return False
            fh.seek(0)
            fh.write(json.dumps(items, ensure_ascii=False, indent=2) + "\n")
            fh.truncate()
            fh.flush()
            os.fsync(fh.fileno())
    except PermissionError as exc:
        _fail(f"{path} must be writable to save resolved location fields", exc)
    except OSError as exc:
        _fail(f"Failed to save resolved location fields to {path}: {exc}", exc)
    return True


def _str_array(
    item: dict[str, Any],
    source_id: str,
    field: str,
    validator: Callable[[str], object] | None = None,
) -> tuple[str, ...]:
    value = item.get(field)
    if value is None:
        return ()
    if not isinstance(value, list):
        _fail(f"RSS source {source_id} field {field} must be a JSON array")
    entries: list[str] = []
    for idx, entry in enumerate(value):
        ep = f"RSS source {source_id} field {field}[{idx}]"
        if not isinstance(entry, str) or not entry.strip():
            _fail(f"{ep} must be a non-empty string")
        if validator is not None:
            try:
                validator(entry)
            except (re.error, SelectorSyntaxError) as exc:
                _fail(f"{ep} is invalid", exc)
        entries.append(entry)
    return tuple(entries)


def load_feeds(path: Path) -> tuple[FeedConfig, ...]:
    feeds: list[FeedConfig] = []
    for idx, item in enumerate(_json_file(path)):
        ip = f"{path}[{idx}]"
        sid = _str_field(item, "id", ip, required=True)
        name = _str_field(item, "name", ip, required=True)
        url = _str_field(item, "url", ip, required=True)
        assert sid is not None and name is not None and url is not None  # noqa: PT018, S101
        feeds.append(
            FeedConfig(
                id=sid,
                name=name,
                url=url,
                verbatim_title_patterns=_str_array(item, sid, "verbatim_title_patterns"),
                forecast_title_patterns=_str_array(item, sid, "forecast_title_patterns"),
                content_remove_selectors=_str_array(item, sid, "content_remove_selectors", compile_selector),
                content_remove_patterns=_str_array(item, sid, "content_remove_patterns", re.compile),
                location_ids=_str_array(item, sid, "location_ids"),
            )
        )
    return tuple(feeds)


def _validate_llm_provider(setting_name: str, provider: str, headers_name: str, headers: Mapping[str, str]) -> None:
    if headers and provider in UNSUPPORTED_DEFAULT_HEADER_PROVIDERS:
        _fail(f"{headers_name} does not support {setting_name}={provider}")
    if provider not in AnyLLM.get_supported_providers():
        _fail(f"Unsupported {setting_name}: {provider}")
    if not AnyLLM.get_provider_class(provider).SUPPORTS_COMPLETION:
        _fail(f"{setting_name} does not support completion: {provider}")
    if provider in UNSUPPORTED_JSON_OBJECT_PROVIDERS:
        _fail(f"{setting_name} does not support required JSON Object output: {provider}")


def _validate_bark_ascii(name: str, value: str | None, lengths: set[int], length_msg: str) -> None:
    if value is None:
        return
    try:
        raw = value.encode("ascii")
    except UnicodeEncodeError as exc:
        _fail(f"{name} must contain only ASCII characters", exc)
    if len(raw) not in lengths:
        _fail(f"{name} {length_msg}")


def _parse_bark_settings() -> tuple[str, str, str, str | None, str | None]:
    device_key = _opt_env("BARK_DEVICE_KEY")
    if device_key is None:
        _fail("Missing required environment variable: BARK_DEVICE_KEY")
    enc_key, enc_iv = _opt_env("BARK_ENCRYPTION_KEY"), _opt_env("BARK_ENCRYPTION_IV")
    _validate_bark_ascii("BARK_ENCRYPTION_KEY", enc_key, {16, 24, 32}, "must contain 16, 24, or 32 ASCII characters")
    _validate_bark_ascii("BARK_ENCRYPTION_IV", enc_iv, {12}, "must contain exactly 12 ASCII characters")
    if (enc_key is None) != (enc_iv is None):
        _fail("BARK_ENCRYPTION_KEY and BARK_ENCRYPTION_IV must be configured together")
    base_url = _env("BARK_BASE_URL", BARK_BASE_URL).rstrip("/")
    try:
        parsed = urlsplit(base_url)
        hostname, port = parsed.hostname, parsed.port
    except ValueError as exc:
        _fail("BARK_BASE_URL must be a valid absolute HTTP(S) URL", exc)
    if (
        parsed.scheme not in {"http", "https"}
        or hostname is None
        or parsed.username is not None
        or parsed.password is not None
        or port == 0
        or parsed.query
        or parsed.fragment
    ):
        _fail("BARK_BASE_URL must be an absolute HTTP(S) URL without credentials or parameters")
    group = _env("BARK_GROUP", "weather-briefing")
    if not group:
        _fail("BARK_GROUP must not be empty")
    return device_key, base_url, group, enc_key, enc_iv


@dataclass(frozen=True, slots=True)
class Settings:
    api_key: str | None
    llm_provider: str
    llm_model: str
    llm_base_url: str | None
    llm_extra_headers: Mapping[str, str]
    llm_fallback_provider: str | None
    llm_fallback_model: str | None
    llm_fallback_extra_headers: Mapping[str, str]
    llm_max_output_tokens: int
    llm_max_attempts: int
    http_timeout_seconds: float
    timezone: pendulum.Timezone
    locations_path: Path
    locations: tuple[LocationSpec, ...]
    geocoding_api_key: str | None
    geocoding_cache_path: Path
    rss_sources_path: Path
    feeds: tuple[FeedConfig, ...]
    weather_briefings_enabled: bool
    weather_providers: tuple[str, ...] | None
    service_status_providers: tuple[str, ...]
    service_status_publishers: tuple[str, ...]
    service_status_language: str
    qweather_project_id: str | None
    qweather_credential_id: str | None
    qweather_private_key: str | None
    qweather_jwt_lifetime_seconds: int
    qweather_base_url: str | None
    nea_api_key: str | None
    open_meteo_api_key: str | None
    aqicn_api_token: str | None
    state_path: Path
    publisher: str
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    bark_device_key: str | None
    bark_base_url: str
    bark_group: str
    bark_encryption_key: str | None
    bark_encryption_iv: str | None
    rss_max_attempts: int
    rss_retry_min_seconds: float
    rss_retry_max_seconds: float
    rss_stale_hours: int
    rss_failure_threshold: int
    warning_retention_hours: int
    history_hours: int
    llm_history_max_documents: int
    llm_history_max_characters: int
    briefing_max_characters: int
    greeting_hour: int
    greeting_minute: int
    hourly_cron: str
    service_status_cron: str
    debug: bool

    @classmethod
    def from_env(cls) -> Settings:  # noqa: C901, PLR0912, PLR0915
        locations_path = _env_path("BRIEFING_LOCATIONS_FILE", "locations.json")
        rss_sources_path = _env_path("RSS_SOURCES_FILE", "rss-sources.json")
        status_providers = _env_csv(
            "SERVICE_STATUS_PROVIDERS",
            _env("SERVICE_STATUS_PROVIDERS"),
            frozenset(ServiceStatusProviderName),
            label="providers",
            allow_empty=True,
        )
        weather_enabled = locations_path.is_file()
        if not weather_enabled and not (os.getenv("SERVICE_STATUS_PROVIDERS") is not None and bool(status_providers)):
            load_locations(locations_path)
        feeds = load_feeds(rss_sources_path) if weather_enabled else ()
        try:
            tz = pendulum.timezone(_env("BRIEFING_TIMEZONE", "Asia/Shanghai"))
        except (ValueError, KeyError) as exc:
            _fail("Invalid timezone", exc)
        retry_min, retry_max = _env_float("RSS_RETRY_MIN_SECONDS", 3), _env_float("RSS_RETRY_MAX_SECONDS", 5)
        if retry_min < 0 or retry_max < retry_min:
            _fail("RSS retry delay range is invalid")
        selected_pub = _env("PUBLISHER", "telegram")
        if selected_pub not in frozenset(PublisherName):
            _fail(f"PUBLISHER must be one of: {', '.join(sorted(PublisherName))}")
        status_pubs = _env_csv(
            "SERVICE_STATUS_PUBLISHERS",
            _env("SERVICE_STATUS_PUBLISHERS", selected_pub),
            frozenset(PublisherName),
            label="publishers",
        )
        bark_selected = selected_pub == PublisherName.BARK
        tg_token, tg_chat = _opt_env("TELEGRAM_BOT_TOKEN"), _opt_env("TELEGRAM_CHAT_ID")
        if selected_pub == PublisherName.TELEGRAM or (status_providers and PublisherName.TELEGRAM in status_pubs):
            if tg_token is None:
                _fail("Missing required environment variable: TELEGRAM_BOT_TOKEN")
            if tg_chat is None:
                _fail("Missing required environment variable: TELEGRAM_CHAT_ID")
        max_chars = (
            _env_int("BRIEFING_MAX_CHARACTERS", BARK_MAX_MESSAGE_LENGTH, min_value=1, max_value=BARK_MAX_MESSAGE_LENGTH)
            if bark_selected
            else _env_int("BRIEFING_MAX_CHARACTERS", 3500, min_value=1)
        )
        llm_provider = _env("LLM_PROVIDER", "deepseek")
        llm_headers = headers_from_env("LLM_EXTRA_HEADERS")
        _validate_llm_provider("LLM_PROVIDER", llm_provider, "LLM_EXTRA_HEADERS", llm_headers)
        llm_model = _env("LLM_MODEL")
        api_key = _opt_env("DEEPSEEK_API_KEY") if llm_provider == "deepseek" else None
        if llm_provider == "deepseek":
            llm_model = llm_model or _env("DEEPSEEK_MODEL")
            llm_base_url = _opt_env("DEEPSEEK_API_BASE") or _opt_env("DEEPSEEK_BASE_URL")
        else:
            llm_base_url = None
        if not llm_model:
            _fail("Missing required environment variable: LLM_MODEL")
        fb_provider, fb_model = _opt_env("LLM_FALLBACK_PROVIDER"), _opt_env("LLM_FALLBACK_MODEL")
        if (fb_provider is None) != (fb_model is None):
            _fail("LLM_FALLBACK_PROVIDER and LLM_FALLBACK_MODEL must be configured together")
        fb_headers = headers_from_env("LLM_FALLBACK_EXTRA_HEADERS")
        if fb_headers and fb_provider is None:
            _fail("LLM_FALLBACK_EXTRA_HEADERS requires LLM_FALLBACK_PROVIDER and LLM_FALLBACK_MODEL")
        if fb_provider is not None:
            _validate_llm_provider("LLM_FALLBACK_PROVIDER", fb_provider, "LLM_FALLBACK_EXTRA_HEADERS", fb_headers)
        locations = load_locations(locations_path) if weather_enabled else ()
        unknown_locs = {lid for feed in feeds for lid in feed.location_ids} - {loc.id for loc in locations}
        if unknown_locs:
            _fail("RSS sources reference unknown location ids: " + ", ".join(sorted(unknown_locs)))
        if bark_selected or (status_providers and PublisherName.BARK in status_pubs):
            bark_key, bark_url, bark_group, bark_enc_key, bark_enc_iv = _parse_bark_settings()
        else:
            bark_key, bark_url, bark_group, bark_enc_key, bark_enc_iv = (
                None,
                BARK_BASE_URL,
                "weather-briefing",
                None,
                None,
            )
        raw_wp = clean_env(os.getenv("WEATHER_PROVIDERS"))
        weather_provs = (
            _env_csv(
                "WEATHER_PROVIDERS",
                raw_wp,
                frozenset(WeatherProviderName),
                label="providers",
                reject_blank_entries=False,
                reject_duplicates=False,
            )
            if raw_wp is not None
            else None
        )
        if weather_provs is not None:
            _validate_weather_order(weather_provs)
        try:
            status_lang = normalize_language_tag(_env("SERVICE_STATUS_LANGUAGE", "en"))
        except ValueError as exc:
            _fail("SERVICE_STATUS_LANGUAGE must be a supported language tag", exc)
        if status_lang not in _SERVICE_STATUS_LANGUAGES:
            _fail(f"SERVICE_STATUS_LANGUAGE must be one of: {', '.join(sorted(_SERVICE_STATUS_LANGUAGES))}")
        return cls(
            api_key=api_key,
            llm_provider=llm_provider,
            llm_model=llm_model,
            llm_base_url=llm_base_url.rstrip("/") if llm_base_url else None,
            llm_extra_headers=llm_headers,
            llm_fallback_provider=fb_provider,
            llm_fallback_model=fb_model,
            llm_fallback_extra_headers=fb_headers,
            llm_max_output_tokens=_env_int(
                "LLM_MAX_OUTPUT_TOKENS",
                BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS if bark_selected else _DEFAULT_LLM_MAX_OUTPUT_TOKENS,
                min_value=1,
            ),
            llm_max_attempts=_env_int("LLM_MAX_ATTEMPTS", 3, min_value=1),
            http_timeout_seconds=_env_float("HTTP_TIMEOUT_SECONDS", 30, positive=True),
            timezone=tz,
            locations_path=locations_path,
            locations=locations,
            geocoding_api_key=_opt_env("GEOCODING_API_KEY"),
            geocoding_cache_path=_env_path("GEOCODING_CACHE_PATH", "state/geocoding.json"),
            rss_sources_path=rss_sources_path,
            feeds=feeds,
            weather_briefings_enabled=weather_enabled,
            weather_providers=weather_provs,
            service_status_providers=status_providers,
            service_status_publishers=status_pubs,
            service_status_language=status_lang,
            qweather_project_id=_opt_env("QWEATHER_PROJECT_ID"),
            qweather_credential_id=_opt_env("QWEATHER_CREDENTIAL_ID"),
            qweather_private_key=_opt_env("QWEATHER_PRIVATE_KEY"),
            qweather_jwt_lifetime_seconds=_env_int("QWEATHER_JWT_LIFETIME_SECONDS", 900, min_value=1, max_value=86_400),
            qweather_base_url=(_env("QWEATHER_API_HOST").rstrip("/") or None),
            nea_api_key=_opt_env("NEA_API_KEY"),
            open_meteo_api_key=_opt_env("OPEN_METEO_API_KEY"),
            aqicn_api_token=_opt_env("AQICN_API_TOKEN"),
            state_path=state_path_from_env(),
            publisher=selected_pub,
            telegram_bot_token=tg_token,
            telegram_chat_id=tg_chat,
            bark_device_key=bark_key,
            bark_base_url=bark_url,
            bark_group=bark_group,
            bark_encryption_key=bark_enc_key,
            bark_encryption_iv=bark_enc_iv,
            rss_max_attempts=_env_int("RSS_MAX_ATTEMPTS", 3, min_value=1),
            rss_retry_min_seconds=retry_min,
            rss_retry_max_seconds=retry_max,
            rss_stale_hours=_env_int("RSS_STALE_HOURS", 24, min_value=1),
            rss_failure_threshold=_env_int("RSS_FAILURE_THRESHOLD", 3, min_value=1),
            warning_retention_hours=_env_int("WARNING_RETENTION_HOURS", 12, min_value=1),
            history_hours=_env_int("HISTORY_HOURS", 48, min_value=1),
            llm_history_max_documents=_env_int("LLM_HISTORY_MAX_DOCUMENTS", 8, min_value=1, max_value=256),
            llm_history_max_characters=_env_int("LLM_HISTORY_MAX_CHARACTERS", 16_000, min_value=2, max_value=1_000_000),
            briefing_max_characters=max_chars,
            greeting_hour=_env_int("GREETING_HOUR", 8, min_value=0, max_value=23),
            greeting_minute=_env_int("GREETING_MINUTE", 0, min_value=0, max_value=59),
            hourly_cron=_env_cron("BRIEFING_CRON", "9-23", hour_only=True),
            service_status_cron=_env_cron("SERVICE_STATUS_CRON", "*/5 * * * *", hour_only=False),
            debug=_env_bool("DEBUG", default=False),
        )
