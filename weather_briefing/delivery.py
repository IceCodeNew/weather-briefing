from __future__ import annotations

import base64
import json
import logging
import math
import re
import secrets
from dataclasses import dataclass
from html import escape, unescape
from html.parser import HTMLParser
from typing import TYPE_CHECKING, Protocol, TypeVar

import httpx
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .api_client import api_call_extensions
from .i18n import LanguageSupport, localization_table
from .models import (
    Advice,
    Article,
    BriefingResult,
    Conclusion,
    PublisherName,
    RenderedMessage,
    RenderedTextDiagnostics,
    SourceDocument,
    WeatherWarning,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

    from .config import Settings

_LOGGER = logging.getLogger("weather_briefing.publishers")
_ItemT = TypeVar("_ItemT")
_SAFE_REASON = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_BRIEFING_LABELS = localization_table("briefing")
_BRIEFING_LANGUAGES = LanguageSupport(default="en", supported=tuple(_BRIEFING_LABELS))

BARK_BASE_URL = "https://api.day.app"
BARK_MAX_MESSAGE_LENGTH = 650
BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS = 4096
BARK_NOTIFICATION_LEVEL = "timeSensitive"
_BARK_AES_KEY_LENGTHS = frozenset({16, 24, 32})
_BARK_STATUS_REASONS = {
    401: "unauthorized",
    403: "forbidden",
    404: "endpoint-not-found",
    413: "message-too-long",
    429: "rate-limited",
}

_TG_MARKERS: tuple[tuple[str, str], ...] = (
    ("chat not found", "chat-not-found"),
    ("bot was blocked by the user", "bot-blocked"),
    ("user is deactivated", "user-deactivated"),
    ("not enough rights", "insufficient-rights"),
    ("have no rights to send a message", "insufficient-rights"),
    ("can't parse entities", "invalid-html"),
    ("message is too long", "message-too-long"),
    ("message text is empty", "empty-message"),
    ("too many requests", "rate-limited"),
)
_TG_STATUS_REASONS = {401: "bot-token-rejected", 403: "forbidden", 404: "bot-endpoint-not-found", 429: "rate-limited"}
_TG_UNAVAILABLE = frozenset(
    {
        "bot-blocked",
        "bot-endpoint-not-found",
        "bot-token-rejected",
        "chat-migrated",
        "chat-not-found",
        "forbidden",
        "insufficient-rights",
        "user-deactivated",
    }
)


class Publisher(Protocol):
    async def publish(
        self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False
    ) -> None: ...


class MessageRenderer(Protocol):
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage: ...
    def render_verbatim(self, article: Article) -> RenderedMessage: ...
    def render_alert(self, title: str, body: str) -> RenderedMessage: ...


class DeliveryError(RuntimeError):
    def __init__(self, message: str, *, reason: str, channel_unavailable: bool = False) -> None:
        if not isinstance(reason, str) or _SAFE_REASON.fullmatch(reason) is None:
            msg = "Delivery error reason must be a lowercase kebab-case label"
            raise ValueError(msg)
        if not isinstance(channel_unavailable, bool):
            msg = "channel_unavailable must be a bool"
            raise TypeError(msg)
        super().__init__(message)
        self.reason = reason
        self.channel_unavailable = channel_unavailable


class StdoutPublisher:
    async def publish(self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        del single_message, silent
        print(message.body)  # noqa: T201


def briefing_labels(language: str) -> Mapping[str, str]:
    return _BRIEFING_LABELS[_BRIEFING_LANGUAGES.match(language)]


def _ordered_source_ids(result: BriefingResult) -> list[str]:
    ordered = list(result.headline_source_ids)
    for items in (result.conclusions, result.active_warnings, result.disaster_tracking, result.advice):
        for item in items:
            ordered.extend(item.source_ids)
    return list(dict.fromkeys(ordered))


def _plain_msg(body: str, *, title: str | None = None) -> RenderedMessage:
    normalized = title.strip() or None if title is not None else None
    return RenderedMessage(body=body, visible_length=len(body) + len(normalized or ""), title=normalized)


def _format_sections(  # noqa: PLR0913
    result: BriefingResult,
    labels: Mapping[str, str],
    *,
    format_heading: Callable[[str], str],
    format_item: Callable[[Conclusion | Advice], str],
    format_warning: Callable[[WeatherWarning], str],
    compact: bool = False,
    include_weather_heading: bool = True,
) -> list[str]:
    lines: list[str] = []

    def add(heading: str | None, items: tuple[_ItemT, ...], render: Callable[[_ItemT], str]) -> None:
        if not items:
            return
        if heading is not None:
            lines.append(format_heading(heading))
            if not compact:
                lines.append("")
        lines.extend(render(item) for item in items)
        if not compact:
            lines.append("")

    add(labels["weather"] if include_weather_heading else None, result.conclusions, format_item)
    add(labels["warnings"], result.active_warnings, format_warning)
    add(labels["disasters"], result.disaster_tracking, format_item)
    add(labels["advice"], result.advice, format_item)
    return lines


def _source_map(
    articles: tuple[Article, ...],
    context: tuple[SourceDocument, ...],
    fmt: Callable[[str, str], str],
) -> dict[str, str]:
    refs = {a.id: fmt(a.source_name.strip() or a.source_id, a.url) for a in articles}
    refs.update({d.id: fmt(d.name, d.url) for d in context})
    return refs


class PlainTextRenderer:
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        refs = _source_map(reference_articles, context, lambda name, url: f"{name}: {url}")

        def attr(sids: tuple[str, ...]) -> str:
            return labels["attribution"].format(
                sources=labels["plain_source_separator"].join(dict.fromkeys(refs[sid] for sid in sids))
            )

        lines = [f"{result.headline} {attr(result.headline_source_ids)}", ""]
        lines.extend(
            _format_sections(
                result,
                labels,
                format_heading=lambda h: h,
                format_item=lambda i: f"- {i.text} {attr(i.source_ids)}",
                format_warning=lambda w: (
                    f"- {w.title}{labels['status_open']}{w.status}{labels['status_close']}"
                    f"{labels['detail_separator']}{w.detail} {attr(w.source_ids)}"
                ),
            )
        )
        return _plain_msg("\n".join(lines).strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _plain_msg(f"{article.title}\n\n{article.content}")

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _plain_msg(f"{title}\n\n{body}")


class BarkTextRenderer:
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        refs = _source_map(reference_articles, context, lambda name, _url: name)
        numbered: dict[str, str] = {}
        by_name: dict[str, str] = {}
        footer: list[str] = []
        for sid in _ordered_source_ids(result):
            name = " ".join(refs[sid].split()) or sid
            tag = by_name.get(name.casefold())
            if tag is None:
                tag = f"[{len(by_name) + 1}]"
                by_name[name.casefold()] = tag
                footer.append(f"{tag} {name}")
            numbered[sid] = tag

        def attr(sids: tuple[str, ...]) -> str:
            return "".join(dict.fromkeys(numbered[sid] for sid in sids))

        title = f"{result.headline} {attr(result.headline_source_ids)}"
        lines = _format_sections(
            result,
            labels,
            format_heading=lambda h: h,
            format_item=lambda i: f"{i.text} {attr(i.source_ids)}",
            format_warning=lambda w: (
                f"{w.title}{labels['status_open']}{w.status}{labels['status_close']}"
                f"{labels['detail_separator']}{w.detail} {attr(w.source_ids)}"
            ),
            compact=True,
            include_weather_heading=False,
        )
        lines.append("\n".join(footer))
        return _plain_msg("\n".join(lines).strip(), title=title.strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _plain_msg(article.content.strip(), title=article.title)

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _plain_msg(body.strip(), title=title)


def _html_text(value: str) -> str:
    return escape(unescape(value), quote=False)


def _html_msg(body: str) -> RenderedMessage:
    return RenderedMessage(body=body, visible_length=len(BeautifulSoup(body, "html.parser").get_text()))


class TelegramHTMLRenderer:
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        links = _source_map(
            reference_articles,
            context,
            lambda name, url: f'<a href="{escape(url, quote=True)}">{_html_text(name)}</a>',
        )

        def attr(sids: tuple[str, ...]) -> str:
            return labels["attribution"].format(
                sources=labels["html_source_separator"].join(dict.fromkeys(links[sid] for sid in sids))
            )

        lines = [f"<b>{_html_text(result.headline)}</b> {attr(result.headline_source_ids)}", ""]
        lines.extend(
            _format_sections(
                result,
                labels,
                format_heading=lambda h: f"<b>{_html_text(h)}</b>",
                format_item=lambda i: f"• {_html_text(i.text)} {attr(i.source_ids)}",
                format_warning=lambda w: (
                    f"• <b>{_html_text(w.title)}{labels['status_open']}"
                    f"{_html_text(w.status)}{labels['status_close']}</b>"
                    f"{labels['detail_separator']}{_html_text(w.detail)} {attr(w.source_ids)}"
                ),
            )
        )
        return _html_msg("\n".join(lines).strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _html_msg(f"<b>{_html_text(article.title)}</b>\n\n{_html_text(article.content)}")

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _html_msg(f"<b>{_html_text(title)}</b>\n\n{_html_text(body)}")


def split_plain_message(body: str, limit: int) -> tuple[str, ...]:
    if limit <= 0:
        msg = "Message split limit must be positive"
        raise ValueError(msg)
    if not body or len(body) <= limit:
        return (body,)
    chunks: list[str] = []
    remaining = body
    while len(remaining) > limit:
        earliest = len(remaining) - (math.ceil(len(remaining) / limit) - 1) * limit
        nl = remaining.rfind("\n", earliest, limit + 1)
        if nl >= earliest:
            chunks.append(remaining[:nl])
            remaining = remaining[nl + 1 :]
        else:
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


def split_message(body: str, limit: int) -> tuple[str, ...]:
    if limit <= 0:
        msg = "Message split limit must be positive"
        raise ValueError(msg)
    if len(body) <= limit:
        return (body,)
    chunker = _TelegramHTMLChunker(limit)
    chunker.feed(body)
    chunker.close()
    return chunker.finish() or (body,)


class _TelegramHTMLChunker(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=False)
        self._limit = limit
        self._chunks: list[str] = []
        self._parts: list[str] = []
        self._open_tags: list[tuple[str, str]] = []
        self._visible = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        if self._visible == self._limit:
            self._flush()
        start_tag = self.get_starttag_text()
        if start_tag is None:  # pragma: no cover - html.parser contract
            msg = f"HTML parser returned no start tag text for <{tag}>"
            raise TypeError(msg)
        self._parts.append(start_tag)
        self._open_tags.append((tag, start_tag))

    def handle_endtag(self, tag: str) -> None:
        self._parts.append(f"</{tag}>")
        self._open_tags.pop()

    def handle_data(self, data: str) -> None:
        while True:
            avail = self._limit - self._visible
            if avail == 0:
                self._flush()
                avail = self._limit
            if len(data) <= avail:
                self._parts.append(data)
                self._visible += len(data)
                return
            nl = data.rfind("\n", 0, avail + 1)
            cut = nl if nl > 0 else avail
            self._parts.append(data[:cut])
            self._visible += cut
            data = data[cut:]
            self._flush()

    def handle_entityref(self, name: str) -> None:
        self._entity(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._entity(f"&#{name};")

    def finish(self) -> tuple[str, ...]:
        self._flush()
        return tuple(self._chunks)

    def _entity(self, value: str) -> None:
        if self._visible == self._limit:
            self._flush()
        self._parts.append(value)
        self._visible += 1

    def _flush(self) -> None:
        if self._visible == 0:
            return
        closing = (f"</{tag}>" for tag, _ in reversed(self._open_tags))
        self._chunks.append("".join((*self._parts, *closing)))
        self._parts = [start_tag for _, start_tag in self._open_tags]
        self._visible = 0


def _rendered_text_enabled(diagnostics: RenderedTextDiagnostics | None) -> bool:
    if diagnostics is None or not _LOGGER.isEnabledFor(logging.DEBUG):
        return False
    try:
        return diagnostics.rendered_text_logging_enabled()
    except Exception:
        _LOGGER.warning("Rendered text diagnostic state check failed", exc_info=True)
        return False


def _log_rendered_text(diagnostics: RenderedTextDiagnostics | None, stage: str, body: str) -> None:
    if _rendered_text_enabled(diagnostics):
        _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s body=%r", stage, body)


async def _publish_chunks(  # noqa: PLR0913
    platform: str,
    chunks: tuple[str, ...],
    visible_length: int,
    *,
    title: str | None = None,
    diagnostics: RenderedTextDiagnostics | None = None,
    send_chunk: Callable[[str], Awaitable[httpx.Response]],
    classify_error: Callable[[httpx.Response], tuple[str, bool]],
    validate_response: Callable[[httpx.Response], None] | None = None,
) -> None:
    log_text = _rendered_text_enabled(diagnostics)
    title_len = len(title or "")
    for idx, chunk in enumerate(chunks, start=1):
        if log_text:
            stage = f"{platform.lower()}-chunk-{idx}-of-{len(chunks)}"
            if title is not None:
                _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s title=%r body=%r", stage, title, chunk)
            else:
                _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s body=%r", stage, chunk)
        payload_len = title_len + len(chunk)
        response: httpx.Response | None = None
        try:
            response = await send_chunk(chunk)
            response.raise_for_status()
            if validate_response is not None:
                validate_response(response)
        except httpx.HTTPStatusError as exc:
            reason, unavailable = classify_error(exc.response)
            _LOGGER.warning(
                "%s delivery rejected index=%d/%d message_visible_characters=%d payload_characters=%d "
                "status_code=%d reason=%s",
                platform,
                idx,
                len(chunks),
                visible_length,
                payload_len,
                exc.response.status_code,
                reason,
            )
            msg = f"{platform} delivery failed ({reason})"
            raise DeliveryError(msg, reason=reason, channel_unavailable=unavailable) from None
        except httpx.RequestError as exc:
            _LOGGER.info(
                "%s delivery request failed index=%d/%d message_visible_characters=%d payload_characters=%d reason=%s",
                platform,
                idx,
                len(chunks),
                visible_length,
                payload_len,
                type(exc).__name__,
            )
            msg = f"{platform} delivery failed (request-error)"
            raise DeliveryError(msg, reason="request-error") from None
        except ValueError:
            _LOGGER.warning(
                "%s delivery returned an invalid success response index=%d/%d status_code=%d",
                platform,
                idx,
                len(chunks),
                response.status_code if response is not None else 0,
            )
            msg = f"{platform} delivery failed (invalid-response)"
            raise DeliveryError(msg, reason="invalid-response") from None
        _LOGGER.debug("%s chunk accepted: index=%d/%d payload_characters=%d", platform, idx, len(chunks), payload_len)


def telegram_error_reason(response: httpx.Response) -> tuple[str, bool]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        params = payload.get("parameters")
        if isinstance(params, dict) and type(params.get("migrate_to_chat_id")) is int:
            return "chat-migrated", True
        if isinstance(desc := payload.get("description"), str):
            lowered = desc.casefold()
            for marker, reason in _TG_MARKERS:
                if marker in lowered:
                    return reason, reason in _TG_UNAVAILABLE
    reason = _TG_STATUS_REASONS.get(response.status_code, "api-error")
    return reason, reason in _TG_UNAVAILABLE


class TelegramPublisher:
    MAX_MESSAGE_LENGTH = 4096

    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        chat_id: str,
        diagnostics: RenderedTextDiagnostics | None = None,
    ) -> None:
        self._client = client
        self._url = f"https://api.telegram.org/bot{token}/sendMessage"
        self._chat_id = chat_id
        self._diagnostics = diagnostics

    async def publish(self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        if single_message and message.visible_length > self.MAX_MESSAGE_LENGTH:
            msg = "Telegram single message exceeds the platform limit"
            raise DeliveryError(msg, reason="message-too-long")
        chunks = (message.body,) if single_message else split_message(message.body, self.MAX_MESSAGE_LENGTH)
        _LOGGER.info(
            "Telegram delivery prepared: visible_characters=%d payload_characters=%d chunks=%d "
            "single_message=%s silent=%s",
            message.visible_length,
            len(message.body),
            len(chunks),
            single_message,
            silent,
        )
        await _publish_chunks(
            "Telegram",
            chunks,
            message.visible_length,
            diagnostics=self._diagnostics,
            send_chunk=lambda chunk: self._client.post(
                self._url,
                json={
                    "chat_id": self._chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                    "disable_notification": silent,
                },
                extensions=api_call_extensions("telegram", "send-message", response_error_handled=True),
            ),
            classify_error=telegram_error_reason,
        )


def _ascii_bytes(value: str, label: str) -> bytes:
    try:
        return value.encode("ascii")
    except UnicodeEncodeError as exc:
        msg = f"{label} must contain only ASCII characters"
        raise ValueError(msg) from exc


class BarkEncryptor:
    def __init__(self, key: str, iv: str) -> None:
        key_bytes = _ascii_bytes(key, "Bark encryption key")
        if len(key_bytes) not in _BARK_AES_KEY_LENGTHS:
            msg = "Bark encryption key must contain 16, 24, or 32 ASCII characters"
            raise ValueError(msg)
        if len(_ascii_bytes(iv, "Bark GCM IV")) != 12:  # noqa: PLR2004
            msg = "Bark GCM IV must contain exactly 12 ASCII characters"
            raise ValueError(msg)
        self._cipher = AESGCM(key_bytes)

    def encrypt(self, parameters: Mapping[str, object]) -> tuple[str, str]:
        iv = secrets.token_urlsafe(9)
        plaintext = json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode()
        ciphertext = base64.b64encode(self._cipher.encrypt(iv.encode("ascii"), plaintext, None)).decode("ascii")
        return ciphertext, iv


def bark_error_reason(response: httpx.Response) -> tuple[str, bool]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict) and isinstance(message := payload.get("message"), str):
        lowered = message.casefold()
        if "failed to get device token" in lowered or "invalid device key" in lowered:
            return "device-key-rejected", True
        if "payloadtoolarge" in lowered or "payload too large" in lowered:
            return "message-too-long", False
    return _BARK_STATUS_REASONS.get(response.status_code, "api-error"), response.status_code == 404  # noqa: PLR2004


def _validate_bark_response(response: httpx.Response) -> None:
    payload = response.json()
    if not isinstance(payload, dict) or type(payload.get("code")) is not int or payload["code"] != 200:  # noqa: PLR2004
        msg = "Bark response does not confirm success"
        raise ValueError(msg)


class BarkPublisher:
    # Content must share APNs' 4 KiB payload with Bark metadata.
    MAX_MESSAGE_LENGTH = BARK_MAX_MESSAGE_LENGTH

    def __init__(  # noqa: PLR0913
        self,
        client: httpx.AsyncClient,
        device_key: str,
        encryption_key: str | None = None,
        encryption_iv: str | None = None,
        diagnostics: RenderedTextDiagnostics | None = None,
        *,
        base_url: str = BARK_BASE_URL,
        group: str = "weather-briefing",
        encryptor: BarkEncryptor | None = None,
    ) -> None:
        if not device_key:
            msg = "Bark device key must not be empty"
            raise ValueError(msg)
        if (encryption_key is None) != (encryption_iv is None):
            msg = "Bark encryption key and IV must be configured together"
            raise ValueError(msg)
        if not group:
            msg = "Bark group must not be empty"
            raise ValueError(msg)
        self._client = client
        self._url = f"{base_url.rstrip('/')}/push"
        self._device_key = device_key
        self._group = group
        self._encryptor = encryptor or (
            BarkEncryptor(encryption_key, encryption_iv) if encryption_key and encryption_iv else None
        )
        self._diagnostics = diagnostics

    async def publish(self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        title = message.title
        title_len = len(title or "")
        body_limit = self.MAX_MESSAGE_LENGTH - title_len
        if body_limit <= 0 or (single_message and title_len + len(message.body) > self.MAX_MESSAGE_LENGTH):
            msg = "Bark message exceeds the platform limit"
            raise DeliveryError(msg, reason="message-too-long")
        chunks = (message.body,) if single_message else split_plain_message(message.body, body_limit)
        _LOGGER.info(
            "Bark delivery prepared: visible_characters=%d payload_characters=%d chunks=%d "
            "single_message=%s silent=%s encrypted=%s",
            message.visible_length,
            sum(len(c) + title_len for c in chunks),
            len(chunks),
            single_message,
            silent,
            self._encryptor is not None,
        )

        def payload(chunk: str) -> dict[str, object]:
            params: dict[str, object] = {
                "body": chunk,
                "group": self._group,
                "level": "passive" if silent else BARK_NOTIFICATION_LEVEL,
            }
            if title:
                params["title"] = title
            if self._encryptor is not None:
                ciphertext, iv = self._encryptor.encrypt(params)
                return {"device_key": self._device_key, "ciphertext": ciphertext, "iv": iv}
            return {"device_key": self._device_key, **params}

        await _publish_chunks(
            "Bark",
            chunks,
            message.visible_length,
            title=title,
            diagnostics=self._diagnostics,
            send_chunk=lambda chunk: self._client.post(
                self._url,
                json=payload(chunk),
                extensions=api_call_extensions("bark", "push", response_error_handled=True),
            ),
            classify_error=bark_error_reason,
            validate_response=_validate_bark_response,
        )


@dataclass(frozen=True, slots=True)
class DeliveryProvider:
    renderer: MessageRenderer
    publisher: Publisher
    single_message_limit: int | None = None
    briefing_max_messages: int = 1
    diagnostics: RenderedTextDiagnostics | None = None

    def __post_init__(self) -> None:
        if self.single_message_limit is not None and (
            type(self.single_message_limit) is not int or self.single_message_limit <= 0
        ):
            msg = "single_message_limit must be positive"
            raise ValueError(msg)
        if type(self.briefing_max_messages) is not int or self.briefing_max_messages <= 0:
            msg = "briefing_max_messages must be positive"
            raise ValueError(msg)
        if self.briefing_max_messages > 1 and self.single_message_limit is None:
            msg = "split briefings require a single_message_limit"
            raise ValueError(msg)

    def briefing_limit(self, configured_limit: int) -> int:
        return self.briefing_target(configured_limit) * self.briefing_max_messages

    def briefing_target(self, configured_limit: int) -> int:
        return (
            configured_limit if self.single_message_limit is None else min(configured_limit, self.single_message_limit)
        )

    def briefing_fits(self, message: RenderedMessage, configured_limit: int | None = None) -> bool:
        if self.single_message_limit is None:
            return configured_limit is None or message.visible_length <= configured_limit
        per_msg = (
            self.single_message_limit if configured_limit is None else min(configured_limit, self.single_message_limit)
        )
        if message.title is None:
            return message.visible_length <= per_msg * self.briefing_max_messages
        body_limit = per_msg - len(message.title)
        return body_limit > 0 and len(split_plain_message(message.body, body_limit)) <= self.briefing_max_messages

    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        return self.renderer.render_briefing(result, reference_articles, context)

    async def publish_rendered(
        self,
        message: RenderedMessage,
        *,
        single_message: bool = False,
        silent: bool = False,
    ) -> None:
        _log_rendered_text(self.diagnostics, "briefing", message.body)
        await self.publisher.publish(message, single_message=single_message, silent=silent)

    async def publish_briefing(self, message: RenderedMessage, *, silent: bool = False) -> None:
        if not self.briefing_fits(message):
            msg = "Briefing exceeds the delivery limit"
            raise DeliveryError(msg, reason="message-too-long")
        await self.publish_rendered(message, single_message=self.briefing_max_messages == 1, silent=silent)

    async def publish_verbatim(self, article: Article, *, silent: bool = False) -> None:
        message = self.renderer.render_verbatim(article)
        _LOGGER.debug(
            "Rendered verbatim message: visible_characters=%d payload_characters=%d",
            message.visible_length,
            len(message.body) + len(message.title or ""),
        )
        _log_rendered_text(self.diagnostics, "verbatim", message.body)
        await self.publisher.publish(message, silent=silent)

    async def publish_alert(self, title: str, body: str) -> None:
        message = self.renderer.render_alert(title, body)
        _log_rendered_text(self.diagnostics, "alert", message.body)
        await self.publisher.publish(message)


def delivery_provider(
    settings: Settings,
    client: httpx.AsyncClient,
    diagnostics: RenderedTextDiagnostics | None = None,
    *,
    publisher: str | None = None,
) -> DeliveryProvider:
    selected = publisher or settings.publisher
    if selected == PublisherName.STDOUT:
        return DeliveryProvider(PlainTextRenderer(), StdoutPublisher(), diagnostics=diagnostics)
    if selected == PublisherName.TELEGRAM:
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            msg = "Telegram publisher requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
            raise ValueError(msg)
        return DeliveryProvider(
            TelegramHTMLRenderer(),
            TelegramPublisher(client, settings.telegram_bot_token, settings.telegram_chat_id, diagnostics),
            single_message_limit=TelegramPublisher.MAX_MESSAGE_LENGTH,
            diagnostics=diagnostics,
        )
    if selected == PublisherName.BARK:
        if not settings.bark_device_key:
            msg = "Bark publisher requires BARK_DEVICE_KEY"
            raise ValueError(msg)
        return DeliveryProvider(
            BarkTextRenderer(),
            BarkPublisher(
                client,
                settings.bark_device_key,
                settings.bark_encryption_key,
                settings.bark_encryption_iv,
                diagnostics,
                base_url=settings.bark_base_url,
                group=settings.bark_group,
            ),
            single_message_limit=BarkPublisher.MAX_MESSAGE_LENGTH,
            briefing_max_messages=2,
            diagnostics=diagnostics,
        )
    msg = f"Unsupported publisher: {selected}"
    raise ValueError(msg)


def delivery_providers(
    settings: Settings,
    client: httpx.AsyncClient,
    publishers: tuple[str, ...],
    diagnostics: RenderedTextDiagnostics | None = None,
) -> tuple[DeliveryProvider, ...]:
    if not publishers:
        msg = "At least one publisher is required"
        raise ValueError(msg)
    return tuple(delivery_provider(settings, client, diagnostics, publisher=p) for p in publishers)
