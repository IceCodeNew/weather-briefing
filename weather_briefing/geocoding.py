from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, NoReturn, Protocol

import httpx

from . import __version__
from .api_client import api_call_extensions
from .models import LocationResolution, LocationSpec, ResolvedLocation

NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
NOMINATIM_USER_AGENT = f"weather-briefing/{__version__} (+https://github.com/IceCodeNew/weather-briefing)"
OPEN_METEO_GEOCODING_BASE_URL = "https://geocoding-api.open-meteo.com"

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable
    from pathlib import Path

_LOGGER = logging.getLogger("weather_briefing.geocoding")
_EXCLUDED_MAINLAND_AREAS = frozenset({"hong kong", "香港", "macao", "macau", "澳门", "澳門"})
_ADMIN_SUFFIX_RE = re.compile(r"^.*[市区县镇乡]")
_PRECISION_REDUCTION_PATTERNS = (
    re.compile(r"[0-9\uff10-\uff19]+(?:(?:弄|号|栋|幢|座)(?:楼|室)?|楼|室)$"),
    re.compile(r"[^省市区县旗州盟]+(?:路|街|道|巷|村|里|苑|园|小区)$"),
)


class GeocodingError(RuntimeError):
    def __init__(self, message: str, *, cause_type: type[BaseException] | None = None) -> None:
        super().__init__(message)
        self.cause_type = cause_type


class GeocodingProvider(Protocol):
    async def geocode(self, location: LocationSpec) -> ResolvedLocation: ...


def _fail(msg: str, *, cause_type: type[BaseException] | None = None, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise GeocodingError(msg, cause_type=cause_type) from cause
    raise GeocodingError(msg, cause_type=cause_type) from None


def possibly_mainland_china(latitude: float, longitude: float) -> bool:
    return 18.0 <= latitude <= 53.57 and 73.0 <= longitude <= 135.09  # noqa: PLR2004


def is_geocoded_mainland(country_code: str | None, administrative_area: str | None) -> bool:
    return country_code == "CN" and (administrative_area or "").casefold() not in _EXCLUDED_MAINLAND_AREAS


def normalized_location_name(name: str) -> str:
    return name.replace("地区", "").replace("中国", "").strip()


def location_name_matches(name: str, description: str) -> bool:
    normalized = normalized_location_name(name)
    parts = [p.strip() for p in re.split(r"[,，]", normalized) if p.strip()] or [normalized]  # noqa: RUF001
    pos, lowered = 0, description.casefold()
    for part in parts:
        comp = _ADMIN_SUFFIX_RE.sub("", part).strip() or part
        if (match := re.search(rf"(?<!\w){re.escape(comp.casefold())}(?!\w)", lowered[pos:])) is None:
            return False
        pos += match.end()
    return True


def lower_precision_location_names(name: str) -> tuple[str, ...]:
    candidates: list[str] = []
    current = name.strip()
    for pattern in _PRECISION_REDUCTION_PATTERNS:
        reduced = pattern.sub("", current).strip(" ,，")  # noqa: RUF001
        if reduced and reduced != name and reduced not in candidates:
            candidates.append(reduced)
        current = reduced
    return tuple(candidates)


def _required_name(location: LocationSpec) -> str:
    return (
        name
        if (name := (location.name or "").strip())
        else _fail(f"Geocoding requires a location name for location: {location.id}")
    )


def _log_selection(provider: str, location_id: str, attempt: int, count: int, outcome: str) -> None:
    _LOGGER.info(
        "Geocoding candidate selection provider=%s location_id=%s query_attempt=%d candidate_count=%d outcome=%s",
        provider,
        location_id,
        attempt,
        count,
        outcome,
    )


def _resolved(  # noqa: PLR0913
    loc_id: str,
    name: str,
    lat: float,
    lon: float,
    *,
    country: str | None,
    admin: str | None,
    tz: str | None = None,
    matched_name: str | None = None,
) -> ResolvedLocation:
    return ResolvedLocation(
        loc_id, name, lat, lon, country, admin, tz, is_geocoded_mainland(country, admin), matched_name or name
    )


class OpenMeteoGeocodingProvider:
    def __init__(
        self, client: httpx.AsyncClient, *, base_url: str = OPEN_METEO_GEOCODING_BASE_URL, api_key: str | None = None
    ) -> None:
        self._client, self._base_url, self._api_key = client, base_url.rstrip("/"), api_key

    async def geocode(self, location: LocationSpec) -> ResolvedLocation:
        name = _required_name(location)
        params: dict[str, str | int] = {
            "name": name,
            "count": 5,
            "language": "zh",
            "format": "json",
            **({"apikey": self._api_key} if self._api_key else {}),
        }
        try:
            res = await self._client.get(
                f"{self._base_url}/v1/search", params=params, extensions=api_call_extensions("open-meteo", "geocoding")
            )
            res.raise_for_status()
            payload = res.json()
            results = payload.get("results", []) if isinstance(payload, dict) else None
            if not isinstance(results, list) or not results:
                outcome = "no-results" if isinstance(results, list) else "invalid-response"
                _log_selection("open-meteo", location.id, 1, 0, outcome)
                _fail(f"Open-Meteo geocoding returned {outcome.replace('-', ' ')} for location: {location.id}")
            result = next(
                (
                    item
                    for item in results
                    if isinstance(item, dict)
                    and location_name_matches(
                        name,
                        " ".join(
                            str(v)
                            for f in ("name", "admin1", "admin2", "admin3", "admin4", "country")
                            if (v := item.get(f))
                        ),
                    )
                ),
                None,
            )
            _log_selection("open-meteo", location.id, 1, len(results), "matched" if result else "no-match")
            if result is None:
                _fail(f"Open-Meteo geocoding returned no matching result for location: {location.id}")
            return _resolved(
                location.id,
                name,
                float(result["latitude"]),
                float(result["longitude"]),
                country=str(result.get("country_code", "")).upper() or None,
                admin=str(result.get("admin1", "")).strip() or None,
                tz=str(result.get("timezone", "")).strip() or None,
                matched_name=str(result.get("name", "")).strip() or name,
            )
        except GeocodingError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            _fail(
                f"Open-Meteo geocoding failed for location: {location.id} ({type(exc).__name__})", cause_type=type(exc)
            )


class NominatimGeocodingProvider:
    def __init__(
        self, client: httpx.AsyncClient, *, user_agent: str = NOMINATIM_USER_AGENT, base_url: str = NOMINATIM_BASE_URL
    ) -> None:
        if not user_agent.strip():
            msg = "Nominatim requires an identifying User-Agent"
            raise ValueError(msg)
        self._client, self._user_agent, self._base_url = client, user_agent, base_url.rstrip("/")
        self._lock, self._last_request_at = asyncio.Lock(), 0.0

    async def _request_json(self, path: str, params: dict[str, str | int | float], operation: str) -> object:
        if (delay := 1.0 - (time.monotonic() - self._last_request_at)) > 0:
            await asyncio.sleep(delay)
        res = await self._client.get(
            f"{self._base_url}{path}",
            params=params,
            headers={"User-Agent": self._user_agent},
            extensions=api_call_extensions("nominatim", operation),
        )
        self._last_request_at = time.monotonic()
        res.raise_for_status()
        return res.json()

    async def geocode(self, location: LocationSpec) -> ResolvedLocation:
        name = _required_name(location)
        async with self._lock:
            result: dict[str, Any] | None = None
            for attempt, query in enumerate(dict.fromkeys((normalized_location_name(name), name)), start=1):
                try:
                    results = await self._request_json(
                        "/search", {"q": query, "format": "jsonv2", "addressdetails": 1, "limit": 5}, "geocoding"
                    )
                except httpx.HTTPError as exc:
                    _fail(
                        f"Nominatim geocoding request failed for location: {location.id} ({type(exc).__name__})",
                        cause_type=type(exc),
                    )
                if not isinstance(results, list):
                    _log_selection("nominatim", location.id, attempt, 0, "invalid-response")
                    continue
                result = next(
                    (
                        i
                        for i in results
                        if isinstance(i, dict) and location_name_matches(name, str(i.get("display_name", "")))
                    ),
                    None,
                )
                _log_selection(
                    "nominatim",
                    location.id,
                    attempt,
                    len(results),
                    "matched" if result else ("no-match" if results else "no-results"),
                )
                if result is not None:
                    break
            if result is None:
                _fail(f"Nominatim geocoding returned no result for location: {location.id}")
            try:
                if not isinstance(address := result.get("address", {}), dict):
                    msg = "Nominatim address must be an object"
                    raise TypeError(msg)  # noqa: TRY301
                return _resolved(
                    location.id,
                    name,
                    float(result["lat"]),
                    float(result["lon"]),
                    country=str(address.get("country_code", "")).upper() or None,
                    admin=str(address.get("state") or address.get("province") or "").strip() or None,
                    matched_name=str(result.get("display_name", "")).strip() or name,
                )
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                _fail(
                    f"Nominatim geocoding response validation failed for location: {location.id} "
                    f"({type(exc).__name__})",
                    cause_type=type(exc),
                )

    async def reverse_geocode(self, location: LocationSpec) -> ResolvedLocation:
        if location.latitude is None or location.longitude is None:
            _fail(f"Reverse geocoding requires coordinates for location: {location.id}")
        async with self._lock:
            try:
                result = await self._request_json(
                    "/reverse",
                    {"lat": location.latitude, "lon": location.longitude, "format": "jsonv2", "addressdetails": 1},
                    "reverse-geocoding",
                )
                if not isinstance(result, dict) or not isinstance(address := result.get("address", {}), dict):
                    msg = "Nominatim reverse response must be an object"
                    raise TypeError(msg)  # noqa: TRY301
                if not (display_name := str(result.get("display_name", "")).strip()):
                    msg = "Nominatim reverse response has no display name"
                    raise ValueError(msg)  # noqa: TRY301
                return _resolved(
                    location.id,
                    display_name,
                    location.latitude,
                    location.longitude,
                    country=str(address.get("country_code", "")).upper() or None,
                    admin=str(address.get("state") or address.get("province") or address.get("region") or "").strip()
                    or None,
                    matched_name=display_name,
                )
            except (httpx.HTTPError, TypeError, ValueError, AttributeError) as exc:
                _fail(
                    f"Nominatim reverse geocoding failed for location: {location.id} ({type(exc).__name__})",
                    cause_type=type(exc),
                )


class CachedLocationResolver:
    def __init__(
        self,
        providers: GeocodingProvider | Sequence[GeocodingProvider],
        cache_path: Path,
        *,
        reverse_provider: NominatimGeocodingProvider | None = None,
        reduce_precision: bool = True,
    ) -> None:
        self._providers: tuple[GeocodingProvider, ...] = (
            tuple(providers) if isinstance(providers, Sequence) else (providers,)
        )
        if not self._providers:
            msg = "At least one geocoding provider is required"
            raise ValueError(msg)
        self._cache_path, self._reverse_provider, self._reduce_precision = (
            cache_path,
            reverse_provider,
            reduce_precision,
        )

    async def resolve(self, location: LocationSpec) -> ResolvedLocation:
        return (await self.resolve_with_metadata(location)).location

    async def resolve_with_metadata(self, location: LocationSpec) -> LocationResolution:
        name = (location.name or "").strip() or None
        if location.latitude is not None and location.longitude is not None:
            if name is not None:
                return LocationResolution(
                    ResolvedLocation(
                        location.id,
                        name,
                        location.latitude,
                        location.longitude,
                        None,
                        None,
                        None,
                        possibly_mainland_china(location.latitude, location.longitude),
                        summary_language=location.summary_language,
                        jma_office_code=location.jma_office_code,
                    ),
                    from_cache=False,
                )
            if (reverse := self._reverse_provider) is None:
                _fail(f"No reverse geocoder configured for location: {location.id}")
            key = f"{location.id}:coords:{location.latitude:.7f},{location.longitude:.7f}"
            return await self._resolve_cached(
                location, key, "reverse geocoding", lambda: reverse.reverse_geocode(location)
            )
        required = _required_name(location)
        return await self._resolve_cached(
            location, f"{location.id}:{required}", "geocoding", lambda: self._geocode_forward(location, required)
        )

    async def _geocode_forward(self, location: LocationSpec, name: str) -> ResolvedLocation:
        try:
            return await self._try_providers(location)
        except GeocodingError as exc:
            last_error = exc
        if self._reduce_precision:
            for reduced in lower_precision_location_names(name):
                try:
                    resolved = await self._try_providers(replace(location, name=reduced))
                except GeocodingError as exc:
                    last_error = exc
                    continue
                return replace(resolved, name=name, precision_reduced=True)
            detail = f" ({last_error.cause_type.__name__})" if last_error.cause_type is not None else ""
            _fail(
                f"No geocoder could resolve location at a safe precision: {location.id}{detail}",
                cause_type=last_error.cause_type,
            )
        raise last_error

    async def _try_providers(self, location: LocationSpec) -> ResolvedLocation:
        last_error: GeocodingError | None = None
        for provider in self._providers:
            try:
                return await provider.geocode(location)
            except GeocodingError as exc:
                last_error = exc
        cause = last_error.cause_type if last_error else None
        detail = f" ({cause.__name__})" if cause is not None else ""
        _fail(f"No geocoder could resolve location: {location.id}{detail}", cause_type=cause)

    async def _resolve_cached(
        self, location: LocationSpec, cache_key: str, label: str, fetch: Callable[[], Awaitable[ResolvedLocation]]
    ) -> LocationResolution:
        cache = self._read_cache()
        if (cached := cache.get(cache_key)) is not None:
            if not isinstance(cached, dict):
                _fail(f"Invalid cached {label} record for location: {location.id}")
            try:
                restored = replace(
                    ResolvedLocation(**cached),
                    summary_language=location.summary_language,
                    jma_office_code=location.jma_office_code,
                )
            except (TypeError, ValueError) as exc:
                _fail(
                    f"Invalid cached {label} record for location: {location.id} ({type(exc).__name__})",
                    cause_type=type(exc),
                )
            return LocationResolution(restored, from_cache=True)
        resolved = replace(
            await fetch(), summary_language=location.summary_language, jma_office_code=location.jma_office_code
        )
        record = asdict(resolved)
        # User-selected language and JMA office code live in locations.json, not the provider cache.
        del record["summary_language"], record["jma_office_code"]
        cache[cache_key] = record
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._cache_path.with_suffix(f"{self._cache_path.suffix}.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._cache_path)
        return LocationResolution(resolved, from_cache=False)

    def _read_cache(self) -> dict[str, Any]:
        if not self._cache_path.exists():
            return {}
        try:
            value = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            _fail("Geocoding cache must contain readable JSON", cause=exc)
        if not isinstance(value, dict):
            _fail("Geocoding cache root must be an object")
        return value


def create_location_resolver(
    client: httpx.AsyncClient, cache_path: Path, *, api_key: str | None = None
) -> CachedLocationResolver:
    nominatim = NominatimGeocodingProvider(client)
    return CachedLocationResolver(
        (OpenMeteoGeocodingProvider(client, api_key=api_key), nominatim), cache_path, reverse_provider=nominatim
    )
