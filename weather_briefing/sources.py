"""RSS source adapters."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import random
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING, Protocol

import feedparser
import httpx
import pendulum

from .api_client import api_call_extensions
from .content_cleaners import ContentCleaner, ContentCleaningRules, HTMLContentCleaner
from .models import Article, FeedConfig

if TYPE_CHECKING:
    from time import struct_time

_LOGGER = logging.getLogger("weather_briefing.sources")
_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})


class SourceFetchError(RuntimeError):
    """Raised after a source exhausts all retry attempts."""


class RSSFeedSource(Protocol):
    """Fetch and normalize articles from an RSS feed."""

    async def fetch(self, config: FeedConfig) -> tuple[Article, ...]:
        """Fetch articles for one feed configuration."""
        ...


def _entry_time(entry: feedparser.FeedParserDict) -> pendulum.DateTime | None:
    parsed: struct_time | None = entry.get("published_parsed") or entry.get("updated_parsed")
    if parsed is None:
        return None
    return pendulum.datetime(*parsed[:6], tz="UTC")


def _entry_content(entry: feedparser.FeedParserDict) -> str:
    contents = entry.get("content") or []
    if contents:
        return "\n".join(str(item.get("value", "")) for item in contents).strip()
    return str(entry.get("summary", "")).strip()


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None
    try:
        seconds = int(value)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            return None
        seconds = (pendulum.instance(retry_at) - pendulum.now("UTC")).total_seconds()
    return max(0.0, float(seconds))


def _decoding_headers(response: httpx.Response) -> dict[str, str]:
    """Return the declared charset hint for feedparser when the media type allows it."""
    content_type = response.headers.get("content-type", "")
    media_type, _, parameters = content_type.partition(";")
    if "charset=" not in parameters.lower() or not media_type.strip().lower().endswith("xml"):
        return {}
    return {"content-type": content_type}


class RSSSource:
    """Fetch, retry, clean, and normalize RSS feed entries."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        max_attempts: int,
        retry_min_seconds: float = 3,
        retry_max_seconds: float = 5,
        cleaner: ContentCleaner | None = None,
    ) -> None:
        """Configure RSS retries and optional source-content cleaning."""
        self._client = client
        self._max_attempts = max_attempts
        self._retry_min_seconds = retry_min_seconds
        self._retry_max_seconds = retry_max_seconds
        self._cleaner = cleaner or HTMLContentCleaner()

    async def fetch(self, config: FeedConfig) -> tuple[Article, ...]:
        """Fetch and normalize all usable articles from one RSS source."""
        feed_bytes, response_headers = await self._fetch_with_retry(config)
        # feedparser must get the raw bytes: a decoded str makes it treat the whole
        # document as a URL and urlparse it, and urlsplit memoizes its argument, so
        # each distinct feed body stayed cached as a ~1 MB key plus its split result.
        # Passing the response headers keeps the HTTP charset as a decoding fallback.
        parsed = feedparser.parse(feed_bytes, response_headers=response_headers)
        if parsed.bozo and not parsed.entries:
            msg = f"RSS parser rejected source {config.id}"
            raise SourceFetchError(msg)
        articles: list[Article] = []
        for entry in parsed.entries:
            published_at = _entry_time(entry)
            if published_at is None:
                continue
            url = str(entry.get("link", "")).strip()
            title = str(entry.get("title", "")).strip()
            stable_value = str(entry.get("id") or url or f"{title}:{published_at.isoformat()}")
            article_id = hashlib.sha256(f"{config.id}:{stable_value}".encode()).hexdigest()
            content = self._cleaner.clean(
                _entry_content(entry),
                ContentCleaningRules(
                    config.content_remove_selectors,
                    config.content_remove_patterns,
                ),
            )
            is_verbatim = any(pattern in title for pattern in config.verbatim_title_patterns)
            _LOGGER.debug(
                "Parsed RSS article: source=%s published_at=%s content_characters=%d verbatim=%s",
                config.id,
                published_at.isoformat(),
                len(content),
                is_verbatim,
            )
            if is_verbatim and not content:
                continue
            articles.append(
                Article(
                    id=article_id,
                    source_id=config.id,
                    source_name=config.name,
                    title=title,
                    url=url,
                    published_at=published_at,
                    content=content,
                    is_verbatim=is_verbatim,
                )
            )
        return tuple(articles)

    async def _fetch_with_retry(self, config: FeedConfig) -> tuple[bytes, dict[str, str]]:
        attempts_made = 0
        for attempt in range(1, self._max_attempts + 1):
            retry_after: float | None = None
            try:
                attempts_made += 1
                response = await self._client.get(
                    config.url,
                    extensions=api_call_extensions("rss", "fetch"),
                )
                response.raise_for_status()
            except httpx.TransportError:
                pass
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in _RETRYABLE_STATUS_CODES:
                    break
                retry_after = _retry_after_seconds(exc.response)
            except httpx.HTTPError:
                break
            else:
                return response.content, _decoding_headers(response)
            if attempt < self._max_attempts:
                delay = random.uniform(self._retry_min_seconds, self._retry_max_seconds)  # noqa: S311
                await asyncio.sleep(max(delay, retry_after or 0.0))
        attempt_label = "attempt" if attempts_made == 1 else "attempts"
        msg = f"RSS source {config.id} failed after {attempts_made} {attempt_label}"
        raise SourceFetchError(msg) from None
