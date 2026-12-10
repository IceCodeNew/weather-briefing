from __future__ import annotations

import httpx
import pendulum
import pytest

from weather_briefing.models import ServiceStatusMessage, ServiceSurface
from weather_briefing.service_status import (
    ServiceStatusError,
    StatusFeedProvider,
    official_message_matches,
    service_status_providers,
)


async def test_status_feed_provider_parses_statuspage_inline_and_paragraph_html() -> None:
    rss = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Status</title>'
        b"<item><guid>inc-1</guid><title>Elevated API Errors</title><link>https://status.example/1</link>"
        b"<pubDate>Wed, 01 Jul 2026 08:00:00 GMT</pubDate>"
        b"<description>&lt;p&gt;&lt;strong&gt;Investigating&lt;/strong&gt; - Investigating elevated error rates."
        b"&lt;/p&gt;&lt;ul&gt;&lt;li&gt;Responses (Major Outage)&lt;/li&gt;&lt;/ul&gt;</description></item>"
        b"<item><guid>inc-2</guid><title>ChatGPT Login Slow</title><link>https://status.example/2</link>"
        b"<pubDate>Wed, 01 Jul 2026 08:05:00 GMT</pubDate>"
        b"<description>&lt;p&gt;&lt;b&gt;Status: Identified&lt;/b&gt; Root cause found.&lt;/p&gt;"
        b"&lt;p&gt;Affected components: Login (Degraded), Search (Degraded)&lt;/p&gt;</description></item>"
        b"<item><guid>inc-3</guid><title>Service Update</title><link>https://status.example/3</link>"
        b"<pubDate>Wed, 01 Jul 2026 08:10:00 GMT</pubDate>"
        b"<description>&lt;p&gt;&lt;b&gt;Status:&lt;/b&gt; Monitoring&lt;/p&gt;"
        b"&lt;p&gt;Fix deployed and stable.&lt;/p&gt;"
        b"&lt;p&gt;Affected components: API Service (Operational)&lt;/p&gt;</description></item>"
        b"</channel></rss>"
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=rss))) as client:
        providers = service_status_providers(("openai", "deepseek", "anthropic", "kimi"), client)
        snap = await providers[0].fetch()
        assert len(snap.messages) == 3
        assert snap.messages[0].status == "investigating"
        assert snap.messages[0].surfaces == (ServiceSurface.API,)
        assert snap.messages[1].status == "identified"
        assert snap.messages[1].surfaces == (ServiceSurface.WEB,)
        assert snap.messages[2].status == "monitoring"
        assert snap.messages[2].body == "Fix deployed and stable."

        with pytest.raises(ValueError, match="Unsupported service-status provider"):
            service_status_providers(("unknown",), client)

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=b"<rss><channel></channel></rss>"))
    ) as client:
        prov = StatusFeedProvider(
            client,
            provider_id="x",
            provider_name="X",
            feed_url="https://x",
            classify_component=lambda _: ServiceSurface.OTHER,
        )
        with pytest.raises(ServiceStatusError, match="no incident messages"):
            await prov.fetch()

    anthropic_rss = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel><title>Claude</title>'
        b"<item><guid>a1</guid><title>Claude Console</title><link>https://status.claude.com/1</link>"
        b"<pubDate>Wed, 01 Jul 2026 08:00:00 GMT</pubDate>"
        b"<description>&lt;p&gt;&lt;b&gt;Investigating&lt;/b&gt; - Slow responses.&lt;/p&gt;"
        b"&lt;ul&gt;&lt;li&gt;Claude API (Degraded)&lt;/li&gt;&lt;li&gt;Claude Console (Degraded)&lt;/li&gt;"
        b"&lt;li&gt;Billing (Degraded)&lt;/li&gt;&lt;/ul&gt;</description></item></channel></rss>"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=anthropic_rss))
    ) as client:
        ant_snap = await service_status_providers(("anthropic",), client)[0].fetch()
        assert set(ant_snap.messages[0].surfaces) == {ServiceSurface.API, ServiceSurface.WEB, ServiceSurface.OTHER}

    no_status_rss = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
        b"<item><guid>x</guid><title>Bad</title><pubDate>Wed, 01 Jul 2026 08:00:00 GMT</pubDate>"
        b"<description>Plain text without status tag</description></item></channel></rss>"
    )
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=no_status_rss))
    ) as client:
        with pytest.raises(ServiceStatusError, match="no status"):
            await service_status_providers(("anthropic",), client)[0].fetch()


def test_official_message_language_matching() -> None:
    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="UTC")
    en = ServiceStatusMessage(
        "1",
        "r1",
        "API Outage",
        "investigating",
        "We are investigating API errors.",
        "https://x",
        now,
        (ServiceSurface.API,),
    )
    zh = ServiceStatusMessage(
        "2", "r2", "接口异常", "investigating", "正在排查接口超时问题。", "https://x", now, (ServiceSurface.API,)
    )
    ja = ServiceStatusMessage(
        "3", "r3", "障害発生", "investigating", "現在調査しております。", "https://x", now, (ServiceSurface.API,)
    )
    assert official_message_matches(en, "zh-CN") is True
    assert official_message_matches(zh, "zh-CN") is True
    assert official_message_matches(zh, "ja") is False
    assert official_message_matches(ja, "ja") is True
    assert official_message_matches(ja, "zh-CN") is False
