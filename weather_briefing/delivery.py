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
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

import httpx
from bs4 import BeautifulSoup
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from .api_client import api_call_extensions
from .i18n import localization_table, match_language
from .models import (
    Advice,
    Article,
    BriefingResult,
    Conclusion,
    RenderedMessage,
    RenderedTextDiagnostics,
    SourceDocument,
    WeatherWarning,
)

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping

_LOGGER = logging.getLogger("weather_briefing.publishers")
_ItemT = TypeVar("_ItemT")
FormatMode = Literal["plain", "bark", "telegram"]
_SAFE_REASON = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_BRIEFING_LABELS = localization_table("briefing")

BARK_BASE_URL = "https://api.day.app"
BARK_MAX_MESSAGE_LENGTH = 650
BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS = 4096
BARK_NOTIFICATION_LEVEL = "timeSensitive"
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


def _plain_msg(body: str, *, title: str | None = None) -> RenderedMessage:
    normalized = title.strip() or None if title is not None else None
    return RenderedMessage(body=body, visible_length=len(body) + len(normalized or ""), title=normalized)


def _html_text(value: str) -> str:
    return escape(unescape(value), quote=False)


def _html_msg(body: str) -> RenderedMessage:
    return RenderedMessage(body=body, visible_length=len(BeautifulSoup(body, "html.parser").get_text()))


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


def render_briefing(
    fmt: FormatMode,
    result: BriefingResult,
    reference_articles: tuple[Article, ...],
    context: tuple[SourceDocument, ...],
) -> RenderedMessage:
    labels = _BRIEFING_LABELS[match_language(result.output_language, _BRIEFING_LABELS, "en")]
    raw_refs = {a.id: (a.source_name.strip() or a.source_id, a.url) for a in reference_articles}
    raw_refs.update({d.id: (d.name, d.url) for d in context})
    if fmt == "telegram":
        links = {
            sid: f'<a href="{escape(url, quote=True)}">{_html_text(name)}</a>' for sid, (name, url) in raw_refs.items()
        }

        def attr(sids: tuple[str, ...]) -> str:
            return labels["attribution"].format(
                sources=labels["html_source_separator"].join(dict.fromkeys(links[s] for s in sids))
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
    if fmt == "bark":
        ordered = list(result.headline_source_ids)
        for group in (result.conclusions, result.active_warnings, result.disaster_tracking, result.advice):
            for item in group:
                ordered.extend(item.source_ids)
        numbered, by_name, footer = {}, {}, []
        for sid in dict.fromkeys(ordered):
            name = " ".join(raw_refs[sid][0].split()) or sid
            if (tag := by_name.get(name.casefold())) is None:
                tag = f"[{len(by_name) + 1}]"
                by_name[name.casefold()] = tag
                footer.append(f"{tag} {name}")
            numbered[sid] = tag

        def attr(sids: tuple[str, ...]) -> str:
            return "".join(dict.fromkeys(numbered[s] for s in sids))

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
        return _plain_msg(
            "\n".join(lines).strip(), title=f"{result.headline} {attr(result.headline_source_ids)}".strip()
        )
    refs = {sid: f"{name}: {url}" for sid, (name, url) in raw_refs.items()}

    def attr(sids: tuple[str, ...]) -> str:
        return labels["attribution"].format(
            sources=labels["plain_source_separator"].join(dict.fromkeys(refs[s] for s in sids))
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


def render_pair(fmt: FormatMode, title: str, body: str) -> RenderedMessage:
    if fmt == "telegram":
        return _html_msg(f"<b>{_html_text(title)}</b>\n\n{_html_text(body)}")
    if fmt == "bark":
        return _plain_msg(body.strip(), title=title)
    return _plain_msg(f"{title}\n\n{body}")


def split_plain_message(body: str, limit: int) -> tuple[str, ...]:
    if limit <= 0:
        msg = "Message split limit must be positive"
        raise ValueError(msg)
    if not body or len(body) <= limit:
        return (body,)
    chunks, remaining = [], body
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
            if (avail := self._limit - self._visible) == 0:
                self._flush()
                avail = self._limit
            if len(data) <= avail:
                self._parts.append(data)
                self._visible += len(data)
                return
            cut = nl if (nl := data.rfind("\n", 0, avail + 1)) > 0 else avail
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
        self._chunks.append("".join((*self._parts, *(f"</{tag}>" for tag, _ in reversed(self._open_tags)))))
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
        if isinstance(params := payload.get("parameters"), dict) and type(params.get("migrate_to_chat_id")) is int:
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


def _bark_cipher(key: str, iv: str) -> AESGCM:
    try:
        key_bytes = key.encode("ascii")
    except UnicodeEncodeError as exc:
        msg = "Bark encryption key must contain only ASCII characters"
        raise ValueError(msg) from exc
    if len(key_bytes) not in {16, 24, 32}:
        msg = "Bark encryption key must contain 16, 24, or 32 ASCII characters"
        raise ValueError(msg)
    try:
        iv_bytes = iv.encode("ascii")
    except UnicodeEncodeError as exc:
        msg = "Bark GCM IV must contain only ASCII characters"
        raise ValueError(msg) from exc
    if len(iv_bytes) != 12:  # noqa: PLR2004
        msg = "Bark GCM IV must contain exactly 12 ASCII characters"
        raise ValueError(msg)
    return AESGCM(key_bytes)


def encrypt_bark_payload(cipher: AESGCM, parameters: Mapping[str, object]) -> tuple[str, str]:
    iv = secrets.token_urlsafe(9)
    plaintext = json.dumps(parameters, ensure_ascii=False, separators=(",", ":")).encode()
    return base64.b64encode(cipher.encrypt(iv.encode("ascii"), plaintext, None)).decode("ascii"), iv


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
        self._cipher = _bark_cipher(encryption_key, encryption_iv) if encryption_key and encryption_iv else None
        self._diagnostics = diagnostics

    async def publish(self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        title, title_len = message.title, len(message.title or "")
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
            self._cipher is not None,
        )

        def payload(chunk: str) -> dict[str, object]:
            params: dict[str, object] = {
                "body": chunk,
                "group": self._group,
                "level": "passive" if silent else BARK_NOTIFICATION_LEVEL,
                **({"title": title} if title else {}),
            }
            if self._cipher is not None:
                ciphertext, iv = encrypt_bark_payload(self._cipher, params)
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
    format_mode: FormatMode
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
        return render_briefing(self.format_mode, result, reference_articles, context)

    async def publish_briefing(self, message: RenderedMessage, *, silent: bool = False) -> None:
        if not self.briefing_fits(message):
            msg = "Briefing exceeds the delivery limit"
            raise DeliveryError(msg, reason="message-too-long")
        _log_rendered_text(self.diagnostics, "briefing", message.body)
        await self.publisher.publish(message, single_message=self.briefing_max_messages == 1, silent=silent)

    async def publish_verbatim(self, article: Article, *, silent: bool = False) -> None:
        message = render_pair(self.format_mode, article.title, article.content)
        _LOGGER.debug(
            "Rendered verbatim message: visible_characters=%d payload_characters=%d",
            message.visible_length,
            len(message.body) + len(message.title or ""),
        )
        _log_rendered_text(self.diagnostics, "verbatim", message.body)
        await self.publisher.publish(message, silent=silent)

    async def publish_alert(self, title: str, body: str) -> None:
        message = render_pair(self.format_mode, title, body)
        _log_rendered_text(self.diagnostics, "alert", message.body)
        await self.publisher.publish(message)
