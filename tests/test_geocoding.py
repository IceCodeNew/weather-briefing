from __future__ import annotations

import json
from typing import TYPE_CHECKING

import httpx
import pytest

from weather_briefing.geocoding import (
    CachedLocationResolver,
    GeocodingError,
    NominatimGeocodingProvider,
    OpenMeteoGeocodingProvider,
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
