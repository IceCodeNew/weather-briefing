from __future__ import annotations

import asyncio

import httpx
import pytest

from weather_briefing.models import FeedConfig
from weather_briefing.sources import ContentCleaningError, RSSSource, SourceFetchError, clean_html_content


def test_clean_html_content_strips_noise_selectors_patterns_and_rejects_bad_rules() -> None:
    html = """
    <div><!-- comment -->
      <script>bad()</script><style>.x{}</style>
      <p class="banner">Subscribe now</p>
      <p>2026-07-01 08:00</p>
      <p>Heavy rain expected this afternoon.</p>
      <p>Footer promo</p>
    </div>
    """
    cleaned = clean_html_content(html, remove_selectors=(".banner",), remove_patterns=(r"^Footer",))
    assert cleaned == "Heavy rain expected this afternoon."

    with pytest.raises(ContentCleaningError, match="selector"):
        clean_html_content("<p>hi</p>", remove_selectors=("[invalid",))
    with pytest.raises(ContentCleaningError, match="pattern"):
        clean_html_content("<p>hi</p>", remove_patterns=("(",))


async def test_rss_source_parses_content_skips_empty_verbatim_and_retries_transient_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>Feed</title>
      <item><guid>1</guid><title>Daily Forecast</title><link>https://example.com/1</link>
        <pubDate>Wed, 01 Jul 2026 00:00:00 GMT</pubDate>
        <description>&lt;p&gt;Clear skies.&lt;/p&gt;</description></item>
      <item><guid>2</guid><title>Daily Forecast Empty</title><link>https://example.com/2</link>
        <pubDate>Wed, 01 Jul 2026 01:00:00 GMT</pubDate>
        <description>&lt;script&gt;only noise&lt;/script&gt;</description></item>
      <item><guid>3</guid><title>No Date</title><description>ignored</description></item>
    </channel></rss>"""

    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "4"})
        if calls == 2:
            return httpx.Response(503, headers={"Retry-After": "Wed, 01 Jul 2020 00:00:00 GMT"})
        return httpx.Response(200, content=rss_xml, headers={"Content-Type": "application/rss+xml"})

    cfg = FeedConfig("f1", "Official", "https://example.com/rss", verbatim_title_patterns=("Daily Forecast",))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        articles = await RSSSource(client, max_attempts=3, retry_min_seconds=0, retry_max_seconds=0).fetch(cfg)

    assert len(articles) == 1
    assert articles[0].title == "Daily Forecast"
    assert articles[0].content == "Clear skies."
    assert articles[0].is_verbatim is True
    assert sleeps == [4.0, 0.0]


async def test_rss_source_fails_fast_on_404_and_rejects_bozo_empty_feed() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if request.url.path == "/404":
            return httpx.Response(404)
        return httpx.Response(200, content=b"<not-valid-xml")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        src = RSSSource(client, max_attempts=3, retry_min_seconds=0, retry_max_seconds=0)
        with pytest.raises(SourceFetchError, match="failed after 1 attempt"):
            await src.fetch(FeedConfig("f404", "F", "https://example.com/404"))
        assert attempts == 1
        with pytest.raises(SourceFetchError, match="RSS parser rejected"):
            await src.fetch(FeedConfig("fbad", "F", "https://example.com/bad"))
