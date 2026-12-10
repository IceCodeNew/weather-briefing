from __future__ import annotations

from typing import TYPE_CHECKING

import httpx
import pendulum
import pytest

from weather_briefing.delivery import DeliveryProvider
from weather_briefing.llm import LLMError
from weather_briefing.models import RenderedMessage, ServiceStatusMessage, ServiceStatusSnapshot, ServiceSurface
from weather_briefing.persistence import SQLiteStateStore
from weather_briefing.service_status import (
    ServiceStatusError,
    ServiceStatusMonitor,
    StatusFeedProvider,
    official_message_matches,
    service_status_providers,
)

if TYPE_CHECKING:
    from pathlib import Path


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

    # Anthropic keyword classifier covers API, Web, and Other surfaces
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

    # Malformed incident without status fails with ServiceStatusError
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


class _StubStatusProvider(StatusFeedProvider):
    def __init__(self, msgs: tuple[ServiceStatusMessage, ...] | Exception) -> None:
        self._msgs = msgs

    async def fetch(self) -> ServiceStatusSnapshot:
        if isinstance(self._msgs, Exception):
            raise self._msgs
        return ServiceStatusSnapshot("service-status:kimi", "Kimi Status", self._msgs)


class _StubStatusLLM:
    def __init__(self) -> None:
        self.decisions = 0

    async def summarize(self, system_prompt: str, payload: dict[str, object]) -> dict[str, object]:
        return {}

    async def decide_notification(self, system_prompt: str, payload: dict[str, object]) -> bool:
        self.decisions += 1
        return True

    async def translate_service_status(self, title: str, body: str, target_language: str) -> tuple[str, str]:
        msg = "translation unavailable"
        raise LLMError(msg)

    async def aclose(self) -> None:
        return None


async def test_service_status_monitor_baseline_caching_translation_fallback_and_partial_retry(tmp_path: Path) -> None:
    now = pendulum.datetime(2026, 7, 1, 8, 0, tz="UTC")
    resolved_old = ServiceStatusMessage(
        "inc-old", "rev-old", "Old", "resolved", "Done.", "https://s/old", now, (ServiceSurface.API,)
    )
    active = ServiceStatusMessage(
        "inc-1", "rev-1", "接口异常", "investigating", "正在排查问题。", "https://s/1", now, (ServiceSurface.API,)
    )

    sent: dict[str, list[str]] = {"p1": [], "p2": []}
    fail_p2 = True

    async def send_p1(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        sent["p1"].append(message.body)

    async def send_p2(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        if fail_p2:
            err = "p2 down"
            raise RuntimeError(err)
        sent["p2"].append(message.body)

    deliveries = (("p1", DeliveryProvider("plain", send_p1)), ("p2", DeliveryProvider("plain", send_p2)))
    llm = _StubStatusLLM()

    with SQLiteStateStore(tmp_path / "status.sqlite3") as store:
        monitor = ServiceStatusMonitor(
            (_StubStatusProvider(ServiceStatusError("provider 2 down")), _StubStatusProvider((resolved_old, active))),
            store,
            deliveries,
            llm,
            language="en",
        )
        # First run: resolved_old suppressed at baseline, active fails on p2 after succeeding on p1
        assert await monitor.run(now) == 0
        assert len(sent["p1"]) == 1
        assert "接口异常" in sent["p1"][0]
        assert len(sent["p2"]) == 0
        assert llm.decisions == 1

        # Second run: decision reused from SQLite, p1 skipped, p2 succeeds
        fail_p2 = False
        assert await monitor.run(now.add(minutes=5)) == 1
        assert len(sent["p1"]) == 1
        assert len(sent["p2"]) == 1
        assert llm.decisions == 1

        # Third run: already handled revision is skipped completely
        assert await monitor.run(now.add(minutes=10)) == 0
        assert llm.decisions == 1
