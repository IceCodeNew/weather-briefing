from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING

import httpx
import pytest

from weather_briefing.geocoding import (
    CachedLocationResolver,
    GeocodingError,
    NominatimGeocodingProvider,
    OpenMeteoGeocodingProvider,
    create_location_resolver,
    is_geocoded_mainland,
    location_name_matches,
    lower_precision_location_names,
    normalized_location_name,
    possibly_mainland_china,
)
from weather_briefing.models import LocationSpec

if TYPE_CHECKING:
    from pathlib import Path


def test_geography_and_precision_reduction_rules() -> None:
    assert possibly_mainland_china(31.23, 121.47) is True
    assert possibly_mainland_china(1.35, 103.82) is False
    assert is_geocoded_mainland("CN", "Shanghai") is True
    assert is_geocoded_mainland("CN", "Hong Kong") is False
    assert is_geocoded_mainland("JP", "Tokyo") is False
    assert normalized_location_name("中国上海地区") == "上海"
    assert location_name_matches("浦东新区, 上海市", "浦东新区, 上海市, 中国") is True
    assert location_name_matches("上海市浦东新区陆家嘴", "陆家嘴, 浦东新区, 上海市, 中国") is True
    assert location_name_matches("Tokyo, Japan", "Osaka, Japan") is False
    assert lower_precision_location_names("上海市浦东新区张杨路100号") == ("上海市浦东新区张杨路", "上海市浦东新区")


async def test_open_meteo_nominatim_forward_reverse_and_cached_resolver(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_sleep(_: float) -> None:
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        if request.url.path == "/v1/search":
            q = request.url.params.get("name", "")
            if q == "Singapore":
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {
                                "name": "Singapore",
                                "latitude": 1.35,
                                "longitude": 103.82,
                                "country_code": "sg",
                                "timezone": "Asia/Singapore",
                            }
                        ]
                    },
                )
            return httpx.Response(200, json={"results": []})
        if request.url.path == "/search":
            q = request.url.params.get("q", "")
            if q == "上海市浦东新区":
                return httpx.Response(
                    200,
                    json=[
                        {
                            "display_name": "上海市浦东新区, 中国",
                            "lat": "31.22",
                            "lon": "121.54",
                            "address": {"country_code": "cn", "state": "上海市"},
                        }
                    ],
                )
            return httpx.Response(200, json=[])
        if request.url.path == "/reverse":
            return httpx.Response(
                200,
                json={"display_name": "Chiyoda, Tokyo, Japan", "address": {"country_code": "jp", "state": "Tokyo"}},
            )
        return httpx.Response(404)

    cache_path = tmp_path / "geocoding.json"
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        resolver = create_location_resolver(client, cache_path)

        # Exact name + coords bypasses geocoding
        direct, cached = await resolver.resolve(LocationSpec("d", "Fixed", 31.2, 121.4))
        assert cached is False
        assert direct.is_mainland_china is True
        assert requests == []

        # Forward exact via Open-Meteo + cache hit on second call
        sg, cached1 = await resolver.resolve(LocationSpec("sg", "Singapore", summary_language="en-GB"))
        assert cached1 is False
        assert sg.country_code == "SG"
        assert sg.summary_language == "en-GB"
        sg2, cached2 = await resolver.resolve(LocationSpec("sg", "Singapore", summary_language="zh-CN"))
        assert cached2 is True
        assert sg2.summary_language == "zh-CN"

        # Precision reduction fallback via Nominatim
        approx, from_cache = await resolver.resolve(LocationSpec("sh", "上海市浦东新区张杨路100号"))
        assert from_cache is False
        assert approx.precision_reduced is True
        assert approx.is_mainland_china is True

        # Reverse geocoding for coordinate-only location
        rev, from_cache_r = await resolver.resolve(LocationSpec("jp", None, 35.69, 139.75))
        assert from_cache_r is False
        assert rev.country_code == "JP"
        assert rev.name == "Chiyoda, Tokyo, Japan"

        # Unresolvable location raises GeocodingError
        with pytest.raises(GeocodingError, match="safe precision"):
            await resolver.resolve(LocationSpec("none", "NoSuchPlaceAnywhere"))


async def test_geocoding_error_guards_and_corrupt_cache(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="User-Agent"):
        NominatimGeocodingProvider(httpx.AsyncClient(), user_agent="   ")
    with pytest.raises(ValueError, match="At least one"):
        CachedLocationResolver((), tmp_path / "c.json")

    bad_cache = tmp_path / "bad.json"
    bad_cache.write_text("{not-json", encoding="utf-8")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(500))) as client:
        resolver = CachedLocationResolver((OpenMeteoGeocodingProvider(client),), bad_cache)
        with pytest.raises(GeocodingError, match="readable JSON"):
            await resolver.resolve(LocationSpec("x", "City"))
        bad_cache.write_text(json.dumps({"x:City": "not-a-dict"}), encoding="utf-8")
        with pytest.raises(GeocodingError, match="Invalid cached"):
            await resolver.resolve(LocationSpec("x", "City"))
        with pytest.raises(GeocodingError, match="No reverse geocoder"):
            await resolver.resolve(LocationSpec("x", None, 1.0, 2.0))
