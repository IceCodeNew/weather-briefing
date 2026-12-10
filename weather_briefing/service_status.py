from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from email.utils import parsedate_to_datetime
from importlib import resources
from typing import TYPE_CHECKING, NoReturn

import feedparser
import httpx
import pendulum
from bs4 import BeautifulSoup, Tag

from .api_client import api_call_extensions
from .llm import LLMError
from .models import ServiceStatusMessage, ServiceStatusProviderName, ServiceStatusSnapshot, ServiceSurface

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from .delivery import DeliveryProvider
    from .llm import LazyServiceStatusLLM, LLMProvider
    from .persistence import SQLiteStateStore

_LOGGER = logging.getLogger("weather_briefing.service_status")
SERVICE_STATUS_NOTIFICATION_PROMPT = (
    resources.files("weather_briefing.data").joinpath("notification_service_status.txt").read_text("utf-8")
)
_STATUS_PREFIX = re.compile(r"^status\s*:\s*", re.IGNORECASE)
_LETTER = re.compile(r"[^\W\d_]", re.UNICODE)
_ASCII_LETTER = re.compile(r"[A-Za-z]")
_HAN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]")
_KANA = re.compile(r"[\u3040-\u30ff]")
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
    return ServiceSurface.WEB if any(m in lowered for m in _WEB_MARKERS) else ServiceSurface.OTHER


def _set_surface(api: frozenset[str], web: frozenset[str]) -> Callable[[str], ServiceSurface]:
    return lambda n: ServiceSurface.API if n in api else (ServiceSurface.WEB if n in web else ServiceSurface.OTHER)


def _entry_time(entry: feedparser.FeedParserDict, provider_name: str) -> pendulum.DateTime:
    if not isinstance(value := entry.get("published") or entry.get("updated"), str) or not value.strip():
        _fail(f"{provider_name} status message has no publication time")
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError) as exc:
        _fail(f"{provider_name} status message has an invalid publication time", exc)
    if parsed.tzinfo is None:
        _fail(f"{provider_name} status message publication time has no UTC offset")
    return pendulum.instance(parsed)


def _parse_summary(summary: str, provider_name: str) -> tuple[str, str, tuple[str, ...]]:  # noqa: C901, PLR0912
    soup = BeautifulSoup(summary, "html.parser")
    if not isinstance(status_node := soup.find(["b", "strong"]), Tag):
        _fail(f"{provider_name} status message has no status")
    status_text = status_node.get_text(" ", strip=True)
    inline = _STATUS_PREFIX.sub("", status_text).strip()
    status = inline.casefold()
    container = status_node.find_parent("p")
    if not status and isinstance(container, Tag):
        status = container.get_text(" ", strip=True).removeprefix(status_text).strip().casefold()
    if not status:
        _fail(f"{provider_name} status message has an empty status")
    affected = [
        li.get_text(" ", strip=True).rsplit(" (", maxsplit=1)[0]
        for li in soup.find_all("li")
        if li.get_text(" ", strip=True)
    ]
    for p in soup.find_all("p"):
        if (text := p.get_text(" ", strip=True)).casefold().startswith("affected components:"):
            affected.extend(
                part.strip().rsplit("(", maxsplit=1)[0].strip()
                for part in text.partition(":")[2].split(",")
                if part.strip()
            )
    if status_text.casefold().startswith("status"):
        parts: list[str] = []
        if inline:
            for sib in status_node.next_siblings:
                if isinstance(sib, Tag) and sib.name in {"b", "strong"}:
                    break
                if text := (sib.get_text(" ", strip=True) if isinstance(sib, Tag) else str(sib).strip()):
                    parts.append(text)
        if not parts and isinstance(container, Tag):
            for sib in container.next_siblings:
                if isinstance(sib, Tag):
                    if (text := sib.get_text(" ", strip=True)).casefold().startswith("affected components:"):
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


class StatusFeedProvider:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        provider_id: str,
        provider_name: str,
        feed_url: str,
        classify_component: Callable[[str], ServiceSurface],
    ) -> None:
        self._client, self._provider_id, self._provider_name = client, provider_id, provider_name
        self._feed_url, self._classify = feed_url, classify_component

    async def fetch(self) -> ServiceStatusSnapshot:
        try:
            res = await self._client.get(
                self._feed_url, extensions=api_call_extensions(self._provider_id, "status-feed")
            )
            res.raise_for_status()
        except httpx.HTTPError as exc:
            _fail(f"{self._provider_name} status feed request failed", exc)
        parsed = feedparser.parse(res.content)
        if parsed.bozo and not parsed.entries:
            _fail(f"{self._provider_name} status feed is invalid")
        if not (messages := tuple(self._parse_entry(e) for e in parsed.entries)):
            _fail(f"{self._provider_name} status feed has no incident messages")
        return ServiceStatusSnapshot(f"service-status:{self._provider_id}", f"{self._provider_name} Status", messages)

    def _parse_entry(self, entry: feedparser.FeedParserDict) -> ServiceStatusMessage:
        def req(field: str) -> str:
            if not isinstance(val := entry.get(field), str) or not val.strip():
                _fail(f"{self._provider_name} status message field {field} must be non-empty")
            return val.strip()

        incident_id, title, summary = req("id"), req("title"), req("summary")
        url = str(entry.get("link") or incident_id).strip()
        published_at = _entry_time(entry, self._provider_name)
        status, body, affected = _parse_summary(summary, self._provider_name)
        classified = {self._classify(name) for name in (affected or (title,))}
        surfaces = tuple(s for s in ServiceSurface if s in classified)
        rev = hashlib.sha256(
            "\0".join((incident_id, title, status, body, *(s.value for s in surfaces))).encode()
        ).hexdigest()
        return ServiceStatusMessage(incident_id, rev, title, status, body, url, published_at, surfaces)


_PROVIDER_SPECS: dict[str, tuple[str, str, Callable[[str], ServiceSurface]]] = {
    ServiceStatusProviderName.DEEPSEEK: (
        "DeepSeek",
        "https://status.deepseek.com/history.rss",
        lambda n: ServiceSurface.API if "api" in n.casefold() else ServiceSurface.WEB,
    ),
    ServiceStatusProviderName.OPENAI: (
        "OpenAI",
        "https://status.openai.com/history.rss",
        _set_surface(_OPENAI_API, _OPENAI_WEB),
    ),
    ServiceStatusProviderName.ANTHROPIC: ("Anthropic", "https://status.claude.com/history.rss", _keyword_surface),
    ServiceStatusProviderName.KIMI: (
        "Kimi",
        "https://status.moonshot.cn/history.rss",
        _set_surface(_KIMI_API, _KIMI_WEB),
    ),
}


def service_status_providers(names: tuple[str, ...], client: httpx.AsyncClient) -> tuple[StatusFeedProvider, ...]:
    def build(name: str) -> StatusFeedProvider:
        if (spec := _PROVIDER_SPECS.get(name)) is None:
            msg = f"Unsupported service-status provider: {name}"
            raise ValueError(msg)
        return StatusFeedProvider(
            client, provider_id=name, provider_name=spec[0], feed_url=spec[1], classify_component=spec[2]
        )

    return tuple(build(n) for n in names)


def official_message_matches(message: ServiceStatusMessage, target_language: str) -> bool:
    def looks_en(text: str) -> bool:
        letters, ascii_l = len(_LETTER.findall(text)), len(_ASCII_LETTER.findall(text))
        return ascii_l > 0 if letters == ascii_l else (ascii_l >= 20 and ascii_l / letters >= 0.75)  # noqa: PLR2004

    text = f"{message.title}\n{message.body}"
    if looks_en(message.body) or looks_en(text):
        return True
    if target_language == "zh-CN":
        return bool(_HAN.search(text)) and not _KANA.search(text)
    return bool(_KANA.search(text)) if target_language == "ja" else False


class ServiceStatusMonitor:
    def __init__(
        self,
        providers: Sequence[StatusFeedProvider],
        state: SQLiteStateStore,
        deliveries: Sequence[tuple[str, DeliveryProvider]],
        llm: LLMProvider | LazyServiceStatusLLM,
        *,
        language: str = "en",
    ) -> None:
        self._providers = tuple(providers)
        self._state = state
        self._deliveries = tuple(deliveries)
        self._llm = llm
        self._language = language

    async def run(self, now: pendulum.DateTime) -> int:
        snapshots: list[ServiceStatusSnapshot] = []
        pending_cancel: BaseException | None = None
        for res in await asyncio.gather(*(p.fetch() for p in self._providers), return_exceptions=True):
            if isinstance(res, Exception):
                _LOGGER.warning("Service-status provider failed: %s", res)
            elif isinstance(res, BaseException):
                pending_cancel = pending_cancel or res
            else:
                snapshots.append(res)
        if pending_cancel is not None:
            raise pending_cancel
        _LOGGER.info("Fetched %d/%d service-status source(s)", len(snapshots), len(self._providers))
        published = 0
        for snap in snapshots:
            for msg in snap.messages:
                try:
                    if await self._process_message(snap, msg, now):
                        published += 1
                except Exception:
                    _LOGGER.exception(
                        "Service-status message processing failed source=%s incident=%s",
                        snap.source_id,
                        msg.incident_id,
                    )
        return published

    async def _process_message(
        self, snapshot: ServiceStatusSnapshot, message: ServiceStatusMessage, now: pendulum.DateTime
    ) -> bool:
        prev = self._state.service_status_message_state(snapshot.source_id, message.incident_id)
        if prev is not None and prev.handled_revision_id == message.revision_id:
            return False
        self._state.observe_service_status_message(snapshot.source_id, message)
        if prev is None and message.status == "resolved":
            self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
            return False
        if prev is not None and prev.decided_revision_id == message.revision_id and prev.should_notify is not None:
            should_notify = prev.should_notify
        else:
            prev_msg: dict[str, object] | None = None
            if (
                prev is not None
                and prev.handled_title is not None
                and prev.handled_status is not None
                and prev.handled_body is not None
            ):
                prev_msg = {"title": prev.handled_title, "status": prev.handled_status, "body": prev.handled_body}
                if prev.handled_surfaces is not None:
                    prev_msg["surfaces"] = [s.value for s in prev.handled_surfaces]
            should_notify = await self._llm.decide_notification(
                SERVICE_STATUS_NOTIFICATION_PROMPT,
                {
                    "source": snapshot.source_name,
                    "previous": prev_msg,
                    "current": {
                        "title": message.title,
                        "status": message.status,
                        "body": message.body,
                        "surfaces": [s.value for s in message.surfaces],
                        "published_at": message.published_at.to_iso8601_string(),
                    },
                },
            )
            self._state.mark_service_status_message_decided(
                snapshot.source_id, message.incident_id, message.revision_id, should_notify=should_notify
            )
        if not should_notify:
            self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
            return False
        title, body = message.title, message.body
        if not official_message_matches(message, self._language):
            try:
                title, body = await self._llm.translate_service_status(title, body, self._language)
            except LLMError as exc:
                _LOGGER.warning(
                    "Service-status translation failed; using the official original text error_type=%s",
                    type(exc).__name__,
                )
        if not await self._deliver(snapshot.source_id, message, now, title, body):
            return False
        self._state.mark_service_status_message_handled(snapshot.source_id, message, now)
        return True

    async def _deliver(
        self, source_id: str, message: ServiceStatusMessage, now: pendulum.DateTime, title: str, body: str
    ) -> bool:
        delivered = self._state.service_status_delivered_publishers(source_id, message.incident_id, message.revision_id)
        all_delivered = True
        for pub_id, delivery in self._deliveries:
            if pub_id in delivered:
                continue
            try:
                await delivery.publish_alert(title, f"{body}\n\n{message.url}")
            except Exception as exc:  # noqa: BLE001
                _LOGGER.warning(
                    "Service-status delivery failed source=%s publisher=%s error_type=%s",
                    source_id,
                    pub_id,
                    type(exc).__name__,
                )
                all_delivered = False
                continue
            self._state.mark_service_status_message_delivered(
                source_id, message.incident_id, message.revision_id, pub_id, now
            )
        return all_delivered
