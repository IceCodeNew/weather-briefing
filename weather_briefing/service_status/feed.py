from __future__ import annotations

import hashlib
import re
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, NoReturn

import feedparser
import httpx
import pendulum
from bs4 import BeautifulSoup, Tag

from weather_briefing.api_client import api_call_extensions
from weather_briefing.models import (
    ServiceStatusMessage,
    ServiceStatusProviderName,
    ServiceStatusSnapshot,
    ServiceSurface,
)

if TYPE_CHECKING:
    from collections.abc import Callable

ANTHROPIC_STATUS_FEED_URL = "https://status.claude.com/history.rss"
ANTHROPIC_STATUS_PAGE_URL = "https://status.claude.com"
DEEPSEEK_STATUS_FEED_URL = "https://status.deepseek.com/history.rss"
DEEPSEEK_STATUS_PAGE_URL = "https://status.deepseek.com"
KIMI_STATUS_FEED_URL = "https://status.moonshot.cn/history.rss"
KIMI_STATUS_PAGE_URL = "https://status.moonshot.cn"
OPENAI_STATUS_FEED_URL = "https://status.openai.com/history.rss"
OPENAI_STATUS_PAGE_URL = "https://status.openai.com"

_STATUS_PREFIX = re.compile(r"^status\s*:\s*", re.IGNORECASE)
_WEB_MARKERS = ("web", ".ai", "chat", "console", "portal", "sign in", "search")
_OPENAI_API = frozenset(
    {
        "Ads API",
        "Audio",
        "Batch",
        "Codex API",
        "Compliance API",
        "Embeddings",
        "Files",
        "Fine-tuning",
        "Images",
        "Moderations",
        "Responses",
    }
)
_OPENAI_WEB = frozenset(
    {
        "Ads Manager",
        "ChatGPT Atlas",
        "ChatGPT Work",
        "Connectors/Apps",
        "Conversations",
        "Deep Research",
        "GPTs",
        "Login",
        "Search",
        "Sites",
        "Sora",
    }
)
_KIMI_API = frozenset({"API Service", "Open API"})
_KIMI_WEB = frozenset({"File uploads", "Open Platform Portal", "Search", "Sign In / Sign Up", "Website"})


class ServiceStatusError(RuntimeError):
    pass


def _fail(msg: str, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise ServiceStatusError(msg) from cause
    raise ServiceStatusError(msg)


def _keyword_surface(name: str) -> ServiceSurface:
    lowered = name.casefold()
    if "api" in lowered:
        return ServiceSurface.API
    if any(marker in lowered for marker in _WEB_MARKERS):
        return ServiceSurface.WEB
    return ServiceSurface.OTHER


def _set_surface(api: frozenset[str], web: frozenset[str]) -> Callable[[str], ServiceSurface]:
    def classify(name: str) -> ServiceSurface:
        if name in api:
            return ServiceSurface.API
        if name in web:
            return ServiceSurface.WEB
        return ServiceSurface.OTHER

    return classify


def _deepseek_surface(name: str) -> ServiceSurface:
    return ServiceSurface.API if "api" in name.casefold() else ServiceSurface.WEB


class StatusFeedProvider:
    def __init__(  # noqa: PLR0913
        self,
        client: httpx.AsyncClient,
        *,
        provider_id: str,
        provider_name: str,
        feed_url: str,
        page_url: str,
        classify_component: Callable[[str], ServiceSurface],
    ) -> None:
        self._client = client
        self._provider_id = provider_id
        self._provider_name = provider_name
        self._feed_url = feed_url
        self._page_url = page_url
        self._classify_component = classify_component

    async def fetch(self) -> ServiceStatusSnapshot:
        try:
            response = await self._client.get(
                self._feed_url,
                extensions=api_call_extensions(self._provider_id, "status-feed"),
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            _fail(f"{self._provider_name} status feed request failed", exc)
        parsed = feedparser.parse(response.content)
        if parsed.bozo and not parsed.entries:
            _fail(f"{self._provider_name} status feed is invalid")
        messages = tuple(self._parse_entry(entry) for entry in parsed.entries)
        if not messages:
            _fail(f"{self._provider_name} status feed has no incident messages")
        return ServiceStatusSnapshot(
            source_id=f"service-status:{self._provider_id}",
            source_name=f"{self._provider_name} Status",
            source_url=self._page_url,
            observed_at=max(m.published_at for m in messages),
            messages=messages,
        )

    def _parse_entry(self, entry: feedparser.FeedParserDict) -> ServiceStatusMessage:
        incident_id = _required_entry_text(entry, "id", self._provider_name)
        title = _required_entry_text(entry, "title", self._provider_name)
        url = str(entry.get("link") or incident_id).strip()
        published_at = _entry_time(entry, self._provider_name)
        summary = _required_entry_text(entry, "summary", self._provider_name)
        status, body, affected = _parse_official_summary(summary, self._provider_name)
        classified = {self._classify_component(name) for name in (affected or (title,))}
        surfaces = tuple(s for s in ServiceSurface if s in classified)
        revision_id = hashlib.sha256(
            "\0".join((incident_id, title, status, body, *(s.value for s in surfaces))).encode()
        ).hexdigest()
        return ServiceStatusMessage(
            incident_id=incident_id,
            revision_id=revision_id,
            title=title,
            status=status,
            body=body,
            url=url,
            published_at=published_at,
            surfaces=surfaces,
        )


def _entry_time(entry: feedparser.FeedParserDict, provider_name: str) -> pendulum.DateTime:
    value = entry.get("published") or entry.get("updated")
    if not isinstance(value, str) or not value.strip():
        _fail(f"{provider_name} status message has no publication time")
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _fail(f"{provider_name} status message has an invalid publication time", exc)
    if parsed.tzinfo is None:
        _fail(f"{provider_name} status message publication time has no UTC offset")
    return pendulum.instance(parsed)


def _parse_official_summary(summary: str, provider_name: str) -> tuple[str, str, tuple[str, ...]]:  # noqa: C901, PLR0912
    soup = BeautifulSoup(summary, "html.parser")
    status_node = soup.find(["b", "strong"])
    if not isinstance(status_node, Tag):
        _fail(f"{provider_name} status message has no status")
    status_text = status_node.get_text(" ", strip=True)
    inline_status = _STATUS_PREFIX.sub("", status_text).strip()
    status = inline_status.casefold()
    container = status_node.find_parent("p")
    if not status and isinstance(container, Tag):
        status = container.get_text(" ", strip=True).removeprefix(status_text).strip().casefold()
    if not status:
        _fail(f"{provider_name} status message has an empty status")
    affected = [
        item.get_text(" ", strip=True).rsplit(" (", maxsplit=1)[0]
        for item in soup.find_all("li")
        if item.get_text(" ", strip=True)
    ]
    for paragraph in soup.find_all("p"):
        text = paragraph.get_text(" ", strip=True)
        if text.casefold().startswith("affected components:"):
            affected.extend(
                part.strip().rsplit("(", maxsplit=1)[0].strip()
                for part in text.partition(":")[2].split(",")
                if part.strip()
            )
    if status_text.casefold().startswith("status"):
        parts: list[str] = []
        if inline_status:
            for sib in status_node.next_siblings:
                if isinstance(sib, Tag) and sib.name in {"b", "strong"}:
                    break
                text = sib.get_text(" ", strip=True) if isinstance(sib, Tag) else str(sib).strip()
                if text:
                    parts.append(text)
        if not parts and isinstance(container, Tag):
            for sib in container.next_siblings:
                if not isinstance(sib, Tag):
                    continue
                text = sib.get_text(" ", strip=True)
                if text.casefold().startswith("affected components:"):
                    break
                if text:
                    parts.append(text)
        body = " ".join(parts).strip()
    else:
        if not isinstance(container, Tag):
            _fail(f"{provider_name} status message has no update paragraph")
        text = container.get_text(" ", strip=True)
        _, sep, body = text.partition(" - ")
        if not sep:
            body = text.removeprefix(status_text).strip(" -")
    if not body:
        _fail(f"{provider_name} status message has an empty body")
    return status, body, tuple(affected)


def _required_entry_text(entry: feedparser.FeedParserDict, field: str, provider_name: str) -> str:
    value = entry.get(field)
    if not isinstance(value, str) or not value.strip():
        _fail(f"{provider_name} status message field {field} must be non-empty")
    return value.strip()


_PROVIDER_SPECS: dict[str, tuple[str, str, str, Callable[[str], ServiceSurface]]] = {
    ServiceStatusProviderName.DEEPSEEK: (
        "DeepSeek",
        DEEPSEEK_STATUS_FEED_URL,
        DEEPSEEK_STATUS_PAGE_URL,
        _deepseek_surface,
    ),
    ServiceStatusProviderName.OPENAI: (
        "OpenAI",
        OPENAI_STATUS_FEED_URL,
        OPENAI_STATUS_PAGE_URL,
        _set_surface(_OPENAI_API, _OPENAI_WEB),
    ),
    ServiceStatusProviderName.ANTHROPIC: (
        "Anthropic",
        ANTHROPIC_STATUS_FEED_URL,
        ANTHROPIC_STATUS_PAGE_URL,
        _keyword_surface,
    ),
    ServiceStatusProviderName.KIMI: (
        "Kimi",
        KIMI_STATUS_FEED_URL,
        KIMI_STATUS_PAGE_URL,
        _set_surface(_KIMI_API, _KIMI_WEB),
    ),
}


def service_status_providers(names: tuple[str, ...], client: httpx.AsyncClient) -> tuple[StatusFeedProvider, ...]:
    providers: list[StatusFeedProvider] = []
    for name in names:
        spec = _PROVIDER_SPECS.get(name)
        if spec is None:
            msg = f"Unsupported service-status provider: {name}"
            raise ValueError(msg)
        provider_name, feed_url, page_url, classifier = spec
        providers.append(
            StatusFeedProvider(
                client,
                provider_id=name,
                provider_name=provider_name,
                feed_url=feed_url,
                page_url=page_url,
                classify_component=classifier,
            )
        )
    return tuple(providers)
