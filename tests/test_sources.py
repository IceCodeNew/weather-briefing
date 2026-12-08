from unittest.mock import AsyncMock

import httpx
import pendulum
import pytest

from weather_briefing.models import FeedConfig
from weather_briefing.sources import RSSSource, SourceFetchError, _retry_after_seconds


async def test_rss_source_marks_configured_verbatim_article(caplog) -> None:
    xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><guid>one</guid><title>Official forecast bulletin</title>
    <link>https://example.invalid/one</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>
    <description>full body</description></item></channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=xml)

    with caplog.at_level("DEBUG", logger="weather_briefing.sources"):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            source = RSSSource(client, max_attempts=1)
            articles = await source.fetch(
                FeedConfig(
                    id="authority",
                    name="Authority",
                    url="https://example.invalid/feed",
                    verbatim_title_patterns=("forecast bulletin",),
                )
            )

    assert len(articles) == 1
    assert articles[0].published_at.to_iso8601_string() == "2026-07-12T23:30:00Z"
    assert articles[0].published_at.in_timezone("Asia/Shanghai").to_iso8601_string() == "2026-07-13T07:30:00+08:00"
    assert articles[0].is_verbatim is True
    assert articles[0].content == "full body"
    assert (
        "Parsed RSS article: source=authority published_at=2026-07-12T23:30:00+00:00 content_characters=9 verbatim=True"
    ) in caplog.text
    assert "example.invalid" not in caplog.text


async def test_rss_source_decodes_feed_using_its_declared_xml_encoding() -> None:
    """Decode the feed from its own XML declaration instead of the HTTP charset."""
    xml = (
        '<?xml version="1.0" encoding="gbk"?><rss version="2.0"><channel><title>x</title>'
        "<item><guid>one</guid><title>今日天气</title>"
        "<link>https://example.invalid/one</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>"
        "<description>晴转多云</description></item></channel></rss>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=xml.encode("gbk"), headers={"content-type": "application/rss+xml"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        articles = await RSSSource(client, max_attempts=1).fetch(
            FeedConfig(id="authority", name="Authority", url="https://example.invalid/feed")
        )

    assert len(articles) == 1
    assert articles[0].title == "今日天气"
    assert articles[0].content == "晴转多云"


async def test_rss_source_falls_back_to_the_http_charset() -> None:
    """Decode a feed that names its charset only in the Content-Type header."""
    xml = (
        '<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>'
        "<item><guid>one</guid><title>今日天气</title>"
        "<link>https://example.invalid/one</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>"
        "<description>晴转多云</description></item></channel></rss>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=xml.encode("gbk"),
            headers={"content-type": "application/rss+xml; charset=gbk"},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        articles = await RSSSource(client, max_attempts=1).fetch(
            FeedConfig(id="authority", name="Authority", url="https://example.invalid/feed")
        )

    assert len(articles) == 1
    assert articles[0].title == "今日天气"
    assert articles[0].content == "晴转多云"


async def test_rss_source_skips_verbatim_article_without_cleaned_content() -> None:
    xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><guid>one</guid><title>Official forecast bulletin</title>
    <link>https://example.invalid/one</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>
    <description><![CDATA[<div class="remove-me">page chrome</div>]]></description>
    </item></channel></rss>"""

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=xml))) as client:
        source = RSSSource(client, max_attempts=1)
        articles = await source.fetch(
            FeedConfig(
                id="authority",
                name="Authority",
                url="https://example.invalid/feed",
                verbatim_title_patterns=("forecast bulletin",),
                content_remove_selectors=(".remove-me",),
            )
        )

    assert articles == ()


async def test_rss_source_uses_content_fields_when_available() -> None:
    xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><guid>one</guid><title>Rich article</title>
    <link>https://example.invalid/one</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>
    <content:encoded xmlns:content="http://purl.org/rss/1.0/modules/content/"><![CDATA[full body]]></content:encoded>
    <description>short summary</description></item></channel></rss>"""

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=xml))) as client:
        articles = await RSSSource(client, max_attempts=1).fetch(
            FeedConfig("feed", "Feed", "https://example.invalid/feed")
        )

    assert len(articles) == 1
    assert articles[0].content == "full body"


async def test_rss_source_skips_entry_without_published_time() -> None:
    xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><guid>one</guid><title>No time</title>
    <link>https://example.invalid/one</link><description>body without time</description></item>
    <item><guid>two</guid><title>Has time</title>
    <link>https://example.invalid/two</link><pubDate>Sun, 12 Jul 2026 23:30:00 GMT</pubDate>
    <description>body with time</description></item></channel></rss>"""

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=xml))) as client:
        articles = await RSSSource(client, max_attempts=1).fetch(
            FeedConfig("feed", "Feed", "https://example.invalid/feed")
        )

    assert len(articles) == 1
    assert articles[0].title == "Has time"


async def test_rss_source_rejects_badly_formatted_feed() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text="not xml or rss"))
    ) as client:
        source = RSSSource(client, max_attempts=1)
        with pytest.raises(SourceFetchError, match="RSS parser rejected"):
            await source.fetch(FeedConfig("feed", "Feed", "https://example.invalid/feed"))


async def test_rss_source_retries_with_three_to_five_second_delay(monkeypatch) -> None:
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(503)

    sleep = AsyncMock()
    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)
    monkeypatch.setattr("weather_briefing.sources.random.uniform", lambda low, high: 4.0)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        source = RSSSource(client, max_attempts=3)
        with pytest.raises(SourceFetchError) as caught:
            await source.fetch(FeedConfig("source", "Source", "https://private.example.invalid"))

    assert attempts == 3
    assert sleep.await_count == 2
    sleep.assert_awaited_with(4.0)
    assert "failed after 3 attempts" in str(caught.value)
    assert "private.example.invalid" not in str(caught.value)
    assert caught.value.__cause__ is None


async def test_rss_source_does_not_retry_permanent_http_status(monkeypatch) -> None:
    handler = AsyncMock(return_value=httpx.Response(404))
    sleep = AsyncMock()
    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceFetchError, match="failed after 1 attempt"):
            await RSSSource(client, max_attempts=3).fetch(
                FeedConfig("source", "Source", "https://private.example.invalid")
            )

    assert handler.await_count == 1
    sleep.assert_not_awaited()


async def test_rss_source_does_not_retry_other_http_errors(monkeypatch) -> None:
    attempts = 0
    sleep = AsyncMock()

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "invalid request"
        raise httpx.HTTPError(msg)

    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceFetchError, match="failed after 1 attempt"):
            await RSSSource(client, max_attempts=3).fetch(
                FeedConfig("source", "Source", "https://private.example.invalid")
            )

    assert attempts == 1
    sleep.assert_not_awaited()


async def test_rss_source_retries_transport_errors(monkeypatch) -> None:
    attempts = 0
    sleep = AsyncMock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "connection failed"
            raise httpx.ConnectError(msg, request=request)
        return httpx.Response(
            200,
            content=b"<?xml version='1.0'?><rss version='2.0'><channel /></rss>",
            headers={"content-type": "application/rss+xml"},
        )

    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        articles = await RSSSource(client, max_attempts=2).fetch(
            FeedConfig("source", "Source", "https://private.example.invalid")
        )

    assert articles == ()
    assert attempts == 2
    assert sleep.await_count == 1


async def test_rss_source_reports_exhausted_transport_attempts(monkeypatch) -> None:
    attempts = 0
    sleep = AsyncMock()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        msg = "connection failed"
        raise httpx.ConnectError(msg, request=request)

    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(SourceFetchError, match="failed after 2 attempts"):
            await RSSSource(client, max_attempts=2).fetch(
                FeedConfig("source", "Source", "https://private.example.invalid")
            )

    assert attempts == 2
    assert sleep.await_count == 1


async def test_rss_source_respects_retry_after(monkeypatch) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("weather_briefing.sources.asyncio.sleep", sleep)
    monkeypatch.setattr("weather_briefing.sources.random.uniform", lambda _low, _high: 4.0)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(429, headers={"Retry-After": "12"}))
    ) as client:
        with pytest.raises(SourceFetchError):
            await RSSSource(client, max_attempts=2).fetch(
                FeedConfig("source", "Source", "https://private.example.invalid")
            )

    sleep.assert_awaited_once_with(12.0)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, None),
        ("invalid", None),
        ("Thu, 16 Jul 2026 00:00:10", None),
        ("Thu, 16 Jul 2026 00:00:10 GMT", 10.0),
        ("Thu, 16 Jul 2025 00:00:00 GMT", 0.0),
        ("-1", 0.0),
    ],
)
def test_retry_after_parsing(monkeypatch, value: str | None, expected: float | None) -> None:
    monkeypatch.setattr(
        "weather_briefing.sources.pendulum.now",
        lambda _timezone: pendulum.datetime(2026, 7, 16, tz="UTC"),
    )
    headers = {} if value is None else {"Retry-After": value}

    assert _retry_after_seconds(httpx.Response(503, headers=headers)) == expected


async def test_rss_local_offset_is_normalized_then_restored() -> None:
    xml = """<?xml version="1.0"?><rss version="2.0"><channel><title>x</title>
    <item><guid>one</guid><title>Local publication</title>
    <link>https://example.invalid/one</link>
    <pubDate>Mon, 13 Jul 2026 11:03:56 +0800</pubDate>
    <description>body</description></item></channel></rss>"""

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, text=xml))) as client:
        articles = await RSSSource(client, max_attempts=1).fetch(
            FeedConfig("feed", "Feed", "https://example.invalid/feed")
        )

    assert articles[0].published_at.to_iso8601_string() == "2026-07-13T03:03:56Z"
    assert articles[0].published_at.in_timezone("Asia/Shanghai").to_iso8601_string() == "2026-07-13T11:03:56+08:00"
