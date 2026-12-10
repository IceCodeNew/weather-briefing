from __future__ import annotations

import logging

import httpx
import pendulum
import pytest

from weather_briefing.api_client import LoggedAsyncClient, api_call_context, api_call_extensions
from weather_briefing.i18n import localization_table, localized_labels, match_language, normalize_language_tag
from weather_briefing.time_utils import (
    datetime_timezone_specifier,
    parse_aware_datetime,
    parse_datetime_with_default_timezone,
    require_aware_datetime,
)


def test_language_tag_normalization_and_matching() -> None:
    assert normalize_language_tag("  zh-hans-cn ") == "zh-Hans-CN"
    assert normalize_language_tag("EN-us") == "en-US"
    assert match_language(None, {"en", "zh-CN"}, "en") == "en"
    assert match_language("zh-Hans-CN", {"zh", "en"}, "en") == "zh"
    assert match_language("fr-CA", {"en", "ja"}, "en") == "en"
    with pytest.raises(ValueError, match="BCP 47"):
        normalize_language_tag("not_a_tag!")


def test_localized_labels_fallback_and_missing_language() -> None:
    table = localization_table("briefing")
    assert localized_labels("zh-TW", table) == table["zh-TW"]
    assert localized_labels("en-GB", table) == table["en"]
    with pytest.raises(ValueError, match="No document scaffold labels"):
        localized_labels("fr", table)


def test_time_utils_require_and_parse_aware_datetimes() -> None:
    aware = pendulum.datetime(2026, 7, 1, 8, 0, tz="Asia/Shanghai")
    assert require_aware_datetime(aware, context="test") == aware
    assert datetime_timezone_specifier(aware, context="test") == "Asia/Shanghai"
    fixed = pendulum.datetime(2026, 7, 1, 8, 0, tz=pendulum.fixed_timezone(8 * 3600))
    assert datetime_timezone_specifier(fixed, context="test") == "+08:00"
    with pytest.raises(ValueError, match="explicit timezone"):
        require_aware_datetime(pendulum.naive(2026, 7, 1, 8, 0), context="test")

    parsed = parse_aware_datetime("2026-07-01T08:00:00+08:00", context="Run time")
    assert parsed == aware
    with pytest.raises(ValueError, match="explicit UTC offset"):
        parse_aware_datetime("2026-07-01T08:00:00", context="Run time")
    with pytest.raises(ValueError, match="date and time"):
        parse_datetime_with_default_timezone("P1D", "Asia/Shanghai", context="obs")

    assert parse_datetime_with_default_timezone("2026-07-01T08:00:00", "Asia/Shanghai", context="obs") == aware
    assert parse_datetime_with_default_timezone("2026-07-01T08:00:00", "+08:00", context="obs") == aware
    assert (
        parse_datetime_with_default_timezone("2026-07-01T08:00:00Z", "Asia/Shanghai", context="obs").tzinfo is not None
    )
    with pytest.raises(ValueError, match="default timezone"):
        parse_datetime_with_default_timezone("2026-07-01T08:00:00", "", context="obs")


async def test_logged_async_client_never_logs_urls_or_secrets(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/ok":
            return httpx.Response(200, text="ok")
        if request.url.path == "/handled":
            return httpx.Response(400, text="bad")
        if request.url.path == "/unhandled":
            return httpx.Response(503, text="err")
        msg = "network down"
        raise httpx.ConnectError(msg, request=request)

    caplog.set_level(logging.INFO, logger="weather_briefing.api_client")
    async with LoggedAsyncClient(transport=httpx.MockTransport(handler)) as client:
        with api_call_context("test-svc", "fetch-data"):
            await client.get("https://secret.example/ok?token=topsecret")
        await client.get(
            "https://secret.example/handled",
            extensions=api_call_extensions("test-svc", "push", response_error_handled=True),
        )
        await client.request("CUSTOM1", "https://secret.example/unhandled")
        with pytest.raises(httpx.ConnectError):
            await client.get("https://secret.example/boom", extensions=api_call_extensions("test-svc", "boom"))

    text = caplog.text
    assert "secret.example" not in text
    assert "topsecret" not in text
    assert "API call succeeded provider=test-svc operation=fetch-data method=GET" in text
    assert "API call returned handled error provider=test-svc operation=push method=GET" in text
    assert "API call failed provider=unclassified operation=request method=INVALID" in text
    assert "API call failed provider=test-svc operation=boom method=GET" in text
