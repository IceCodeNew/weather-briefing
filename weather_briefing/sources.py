from __future__ import annotations

import asyncio
import hashlib
import logging
import random
import re
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING

import feedparser
import httpx
import pendulum
from bs4 import BeautifulSoup, Comment
from soupsieve import SelectorSyntaxError

from .api_client import api_call_extensions
from .models import Article, FeedConfig

if TYPE_CHECKING:
    from time import struct_time

_LOGGER = logging.getLogger("weather_briefing.sources")
_RETRYABLE_STATUS_CODES = frozenset({408, 425, 429, 500, 502, 503, 504})
_DEFAULT_REMOVE_SELECTORS = ("script", "style", "noscript", "template", "svg", "canvas", "form", "button", "dialog")
_DEFAULT_REMOVE_PATTERNS = (
    r"^[0-9]{4}(?:年|-)[0-9]{1,2}(?:月|-)[0-9]{1,2}日?(?:\s+[0-9]{1,2}:[0-9]{2}(?::[0-9]{2})?)?$",
)


class SourceFetchError(RuntimeError):
    pass


class ContentCleaningError(ValueError):
    pass


def clean_html_content(
    content: str, remove_selectors: tuple[str, ...] = (), remove_patterns: tuple[str, ...] = ()
) -> str:
    soup = BeautifulSoup(content, "html.parser")
    for comment in soup.find_all(string=lambda value: isinstance(value, Comment)):
        comment.extract()
    try:
        for selector in (*_DEFAULT_REMOVE_SELECTORS, *remove_selectors):
            for element in soup.select(selector):
                element.decompose()
    except SelectorSyntaxError as exc:
        msg = "Invalid content removal selector"
        raise ContentCleaningError(msg) from exc
    try:
        patterns = tuple(re.compile(p) for p in (*_DEFAULT_REMOVE_PATTERNS, *remove_patterns))
    except re.error as exc:
        msg = "Invalid content removal pattern"
        raise ContentCleaningError(msg) from exc
    lines = (line.strip() for line in soup.get_text("\n").splitlines())
    return "\n".join(line for line in lines if line and not any(p.search(line) for p in patterns))


def _retry_after_seconds(response: httpx.Response) -> float | None:
    if (value := response.headers.get("Retry-After")) is None:
        return None
    try:
        return max(0.0, float(int(value)))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            return None
        return max(0.0, (pendulum.instance(retry_at) - pendulum.now("UTC")).total_seconds())


class RSSSource:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        max_attempts: int,
        retry_min_seconds: float = 3,
        retry_max_seconds: float = 5,
    ) -> None:
        self._client, self._max_attempts = client, max_attempts
        self._retry_min_seconds, self._retry_max_seconds = retry_min_seconds, retry_max_seconds

    async def fetch(self, config: FeedConfig) -> tuple[Article, ...]:
        response = await self._fetch_with_retry(config)
        # feedparser must get the raw bytes: given a str it treats the whole document
        # as a URL, and urlsplit memoises its argument, so each feed body stays cached.
        parsed = feedparser.parse(response.content, response_headers=response.headers)
        if parsed.bozo and not parsed.entries:
            msg = f"RSS parser rejected source {config.id}"
            raise SourceFetchError(msg)
        articles: list[Article] = []
        for entry in parsed.entries:
            ts: struct_time | None = entry.get("published_parsed") or entry.get("updated_parsed")
            if ts is None:
                continue
            published_at = pendulum.datetime(*ts[:6], tz="UTC")
            url, title = str(entry.get("link", "")).strip(), str(entry.get("title", "")).strip()
            stable = str(entry.get("id") or url or f"{title}:{published_at.isoformat()}")
            raw_html = (
                "\n".join(str(i.get("value", "")) for i in contents).strip()
                if (contents := entry.get("content") or [])
                else str(entry.get("summary", "")).strip()
            )
            content = clean_html_content(raw_html, config.content_remove_selectors, config.content_remove_patterns)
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
                    hashlib.sha256(f"{config.id}:{stable}".encode()).hexdigest(),
                    config.id,
                    config.name,
                    title,
                    url,
                    published_at,
                    content,
                    is_verbatim,
                )
            )
        return tuple(articles)

    async def _fetch_with_retry(self, config: FeedConfig) -> httpx.Response:
        attempts_made = 0
        for attempt in range(1, self._max_attempts + 1):
            retry_after: float | None = None
            try:
                attempts_made += 1
                response = await self._client.get(config.url, extensions=api_call_extensions("rss", "fetch"))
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
                return response
            if attempt < self._max_attempts:
                delay = random.uniform(self._retry_min_seconds, self._retry_max_seconds)  # noqa: S311
                await asyncio.sleep(max(delay, retry_after or 0.0))
        msg = f"RSS source {config.id} failed after {attempts_made} {'attempt' if attempts_made == 1 else 'attempts'}"
        raise SourceFetchError(msg) from None
