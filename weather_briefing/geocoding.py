from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Protocol

import httpx

from . import __version__
from .api_client import api_call_extensions
from .models import LocationResolution, LocationSpec, ResolvedLocation

NOMINATIM_BASE_URL = "https://nominatim.openstreetmap.org"
NOMINATIM_USER_AGENT = f"weather-briefing/{__version__} (+https://github.com/IceCodeNew/weather-briefing)"
OPEN_METEO_GEOCODING_BASE_URL = "https://geocoding-api.open-meteo.com"

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence
    from pathlib import Path

_LOGGER = logging.getLogger("weather_briefing.geocoding")
_MAINLAND_BOUNDS = (18.0, 53.57, 73.0, 135.09)
_EXCLUDED_MAINLAND_AREAS = frozenset({"hong kong", "香港", "macao", "macau", "澳门", "澳門"})
_REMOVABLE_TERMS = ("地区", "中国")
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


class ReverseGeocodingProvider(Protocol):
    async def reverse_geocode(self, location: LocationSpec) -> ResolvedLocation: ...


def possibly_mainland_china(latitude: float, longitude: float) -> bool:
    lat_min, lat_max, lon_min, lon_max = _MAINLAND_BOUNDS
    return lat_min <= latitude <= lat_max and lon_min <= longitude <= lon_max


def is_geocoded_mainland(country_code: str | None, administrative_area: str | None) -> bool:
    return country_code == "CN" and (administrative_area or "").casefold() not in _EXCLUDED_MAINLAND_AREAS


def normalized_location_name(name: str) -> str:
    for term in _REMOVABLE_TERMS:
        name = name.replace(term, "")
    return name.strip()


def location_name_matches(name: str, description: str) -> bool:
    normalized = normalized_location_name(name)
    parts = [p.strip() for p in re.split(r"[,，]", normalized) if p.strip()] or [normalized]  # noqa: RUF001
    components = [_ADMIN_SUFFIX_RE.sub("", part).strip() or part for part in parts]
    pos = 0
    lowered = description.casefold()
    for component in components:
        match = re.search(rf"(?<!\w){re.escape(component.casefold())}(?!\w)", lowered[pos:])
        if match is None:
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
    name = (location.name or "").strip()
    if not name:
        msg = f"Geocoding requires a location name for location: {location.id}"
        raise GeocodingError(msg)
    return name


def _log_selection(provider: str, location_id: str, attempt: int, count: int, outcome: str) -> None:
    _LOGGER.info(
        "Geocoding candidate selection provider=%s location_id=%s query_attempt=%d candidate_count=%d outcome=%s",
        provider,
        location_id,
        attempt,
        count,
        outcome,
    )


class OpenMeteoGeocodingProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        base_url: str = OPEN_METEO_GEOCODING_BASE_URL,
        api_key: str | None = None,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key

    async def geocode(self, location: LocationSpec) -> ResolvedLocation:
        name = _required_name(location)
        params: dict[str, str | int] = {"name": name, "count": 5, "language": "zh", "format": "json"}
        if self._api_key:
            params["apikey"] = self._api_key
        try:
            response = await self._client.get(
                f"{self._base_url}/v1/search",
                params=params,
                extensions=api_call_extensions("open-meteo", "geocoding"),
            )
            response.raise_for_status()
            payload = response.json()
            results = payload.get("results", []) if isinstance(payload, dict) else None
            if not isinstance(results, list):
                _log_selection("open-meteo", location.id, 1, 0, "invalid-response")
                msg = f"Open-Meteo geocoding returned an invalid response for location: {location.id}"
                raise GeocodingError(msg)  # noqa: TRY301
            if not results:
                _log_selection("open-meteo", location.id, 1, 0, "no-results")
                msg = f"Open-Meteo geocoding returned no results for location: {location.id}"
                raise GeocodingError(msg)  # noqa: TRY301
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
                msg = f"Open-Meteo geocoding returned no matching result for location: {location.id}"
                raise GeocodingError(msg)  # noqa: TRY301
            lat, lon = float(result["latitude"]), float(result["longitude"])
            country = str(result.get("country_code", "")).upper() or None
            admin = str(result.get("admin1", "")).strip() or None
            tz = str(result.get("timezone", "")).strip() or None
        except GeocodingError:
            raise
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
            msg = f"Open-Meteo geocoding failed for location: {location.id} ({type(exc).__name__})"
            raise GeocodingError(msg, cause_type=type(exc)) from None
        return ResolvedLocation(
            id=location.id,
            name=name,
            latitude=lat,
            longitude=lon,
            country_code=country,
            administrative_area=admin,
            timezone=tz,
            is_mainland_china=is_geocoded_mainland(country, admin),
            matched_name=str(result.get("name", "")).strip() or name,
        )


class NominatimGeocodingProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        user_agent: str = NOMINATIM_USER_AGENT,
        base_url: str = NOMINATIM_BASE_URL,
    ) -> None:
        if not user_agent.strip():
            msg = "Nominatim requires an identifying User-Agent"
            raise ValueError(msg)
        self._client = client
        self._user_agent = user_agent
        self._base_url = base_url.rstrip("/")
        self._lock = asyncio.Lock()
        self._last_request_at = 0.0

    async def _request_json(self, path: str, params: dict[str, object], operation: str) -> object:
        delay = 1.0 - (time.monotonic() - self._last_request_at)
        if delay > 0:
            await asyncio.sleep(delay)
        response = await self._client.get(
            f"{self._base_url}{path}",
            params=params,
            headers={"User-Agent": self._user_agent},
            extensions=api_call_extensions("nominatim", operation),
        )
        self._last_request_at = time.monotonic()
        response.raise_for_status()
        return response.json()

    async def geocode(self, location: LocationSpec) -> ResolvedLocation:
        name = _required_name(location)
        queries = tuple(dict.fromkeys((normalized_location_name(name), name)))
        async with self._lock:
            result: dict[str, object] | None = None
            for attempt, query in enumerate(queries, start=1):
                try:
                    results = await self._request_json(
                        "/search",
                        {"q": query, "format": "jsonv2", "addressdetails": 1, "limit": 5},
                        "geocoding",
                    )
                except httpx.HTTPError as exc:
                    msg = f"Nominatim geocoding request failed for location: {location.id} ({type(exc).__name__})"
                    raise GeocodingError(msg, cause_type=type(exc)) from None
                if not isinstance(results, list):
                    _log_selection("nominatim", location.id, attempt, 0, "invalid-response")
                    continue
                result = next(
                    (
                        item
                        for item in results
                        if isinstance(item, dict) and location_name_matches(name, str(item.get("display_name", "")))
                    ),
                    None,
                )
                outcome = "matched" if result else ("no-match" if results else "no-results")
                _log_selection("nominatim", location.id, attempt, len(results), outcome)
                if result is not None:
                    break
            if result is None:
                msg = f"Nominatim geocoding returned no result for location: {location.id}"
                raise GeocodingError(msg)
            try:
                address = result.get("address", {})
                lat, lon = float(result["lat"]), float(result["lon"])
                country = str(address.get("country_code", "")).upper() or None
                admin = str(address.get("state") or address.get("province") or "").strip() or None
            except (KeyError, TypeError, ValueError, AttributeError) as exc:
                msg = (
                    f"Nominatim geocoding response validation failed for location: {location.id} ({type(exc).__name__})"
                )
                raise GeocodingError(msg, cause_type=type(exc)) from None
        return ResolvedLocation(
            id=location.id,
            name=name,
            latitude=lat,
            longitude=lon,
            country_code=country,
            administrative_area=admin,
            timezone=None,
            is_mainland_china=is_geocoded_mainland(country, admin),
            matched_name=str(result.get("display_name", "")).strip() or name,
        )

    async def reverse_geocode(self, location: LocationSpec) -> ResolvedLocation:
        if location.latitude is None or location.longitude is None:
            msg = f"Reverse geocoding requires coordinates for location: {location.id}"
            raise GeocodingError(msg)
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
                display_name = str(result.get("display_name", "")).strip()
                if not display_name:
                    msg = "Nominatim reverse response has no display name"
                    raise ValueError(msg)  # noqa: TRY301
                country = str(address.get("country_code", "")).upper() or None
                admin = (
                    str(address.get("state") or address.get("province") or address.get("region") or "").strip() or None
                )
            except (httpx.HTTPError, TypeError, ValueError, AttributeError) as exc:
                msg = f"Nominatim reverse geocoding failed for location: {location.id} ({type(exc).__name__})"
                raise GeocodingError(msg, cause_type=type(exc)) from None
        return ResolvedLocation(
            id=location.id,
            name=display_name,
            latitude=location.latitude,
            longitude=location.longitude,
            country_code=country,
            administrative_area=admin,
            timezone=None,
            is_mainland_china=is_geocoded_mainland(country, admin),
            matched_name=display_name,
        )


class CachedLocationResolver:
    def __init__(
        self,
        providers: GeocodingProvider | Sequence[GeocodingProvider],
        cache_path: Path,
        *,
        reverse_provider: ReverseGeocodingProvider | None = None,
        reduce_precision: bool = True,
    ) -> None:
        self._providers = (providers,) if not isinstance(providers, (list, tuple)) else tuple(providers)
        if not self._providers:
            msg = "At least one geocoding provider is required"
            raise ValueError(msg)
        self._cache_path = cache_path
        self._reverse_provider = reverse_provider
        self._reduce_precision = reduce_precision

    async def resolve(self, location: LocationSpec) -> ResolvedLocation:
        return (await self.resolve_with_metadata(location)).location

    async def resolve_with_metadata(self, location: LocationSpec) -> LocationResolution:
        name = (location.name or "").strip() or None
        if location.latitude is not None and location.longitude is not None:
            if name is not None:
                return LocationResolution(
                    ResolvedLocation(
                        id=location.id,
                        name=name,
                        latitude=location.latitude,
                        longitude=location.longitude,
                        country_code=None,
                        administrative_area=None,
                        timezone=None,
                        is_mainland_china=possibly_mainland_china(location.latitude, location.longitude),
                        summary_language=location.summary_language,
                        jma_office_code=location.jma_office_code,
                    ),
                    from_cache=False,
                )
            reverse = self._reverse_provider
            if reverse is None:
                msg = f"No reverse geocoder configured for location: {location.id}"
                raise GeocodingError(msg)
            key = f"{location.id}:coords:{location.latitude:.7f},{location.longitude:.7f}"
            return await self._resolve_cached(
                location,
                key,
                "reverse geocoding",
                lambda: reverse.reverse_geocode(location),
            )
        required = _required_name(location)
        return await self._resolve_cached(
            location,
            f"{location.id}:{required}",
            "geocoding",
            lambda: self._geocode_forward(location, required),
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
            msg = f"No geocoder could resolve location at a safe precision: {location.id}{detail}"
            raise GeocodingError(msg, cause_type=last_error.cause_type) from None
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
        msg = f"No geocoder could resolve location: {location.id}{detail}"
        raise GeocodingError(msg, cause_type=cause) from None

    async def _resolve_cached(
        self,
        location: LocationSpec,
        cache_key: str,
        label: str,
        fetch: Callable[[], Awaitable[ResolvedLocation]],
    ) -> LocationResolution:
        cache = self._read_cache()
        cached = cache.get(cache_key)
        if cached is not None:
            if not isinstance(cached, dict):
                msg = f"Invalid cached {label} record for location: {location.id}"
                raise GeocodingError(msg)
            try:
                restored = replace(
                    ResolvedLocation(**cached),
                    summary_language=location.summary_language,
                    jma_office_code=location.jma_office_code,
                )
            except (TypeError, ValueError) as exc:
                msg = f"Invalid cached {label} record for location: {location.id} ({type(exc).__name__})"
                raise GeocodingError(msg, cause_type=type(exc)) from None
            return LocationResolution(restored, from_cache=True)
        resolved = replace(
            await fetch(),
            summary_language=location.summary_language,
            jma_office_code=location.jma_office_code,
        )
        record = asdict(resolved)
        # User-selected language and JMA office code live in locations.json, not the provider cache.
        del record["summary_language"], record["jma_office_code"]
        cache[cache_key] = record
        self._write_cache(cache)
        return LocationResolution(resolved, from_cache=False)

    def _read_cache(self) -> dict[str, Any]:
        if not self._cache_path.exists():
            return {}
        try:
            value = json.loads(self._cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            msg = "Geocoding cache must contain readable JSON"
            raise GeocodingError(msg) from exc
        if not isinstance(value, dict):
            msg = "Geocoding cache root must be an object"
            raise GeocodingError(msg)
        return value

    def _write_cache(self, cache: dict[str, Any]) -> None:
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._cache_path.with_suffix(f"{self._cache_path.suffix}.tmp")
        tmp.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self._cache_path)


def create_location_resolver(
    client: httpx.AsyncClient,
    cache_path: Path,
    *,
    api_key: str | None = None,
) -> CachedLocationResolver:
    nominatim = NominatimGeocodingProvider(client)
    return CachedLocationResolver(
        (OpenMeteoGeocodingProvider(client, api_key=api_key), nominatim),
        cache_path,
        reverse_provider=nominatim,
    )
