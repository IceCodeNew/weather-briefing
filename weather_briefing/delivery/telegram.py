from __future__ import annotations

import logging
from html.parser import HTMLParser
from typing import TYPE_CHECKING

from weather_briefing.api_client import api_call_extensions

from .base import DeliveryError, RenderedTextDiagnostics, publish_chunks

if TYPE_CHECKING:
    import httpx

    from weather_briefing.models import RenderedMessage

_LOGGER = logging.getLogger("weather_briefing.publishers")
_DESCRIPTION_MARKERS: tuple[tuple[str, str], ...] = (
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
_STATUS_REASONS = {401: "bot-token-rejected", 403: "forbidden", 404: "bot-endpoint-not-found", 429: "rate-limited"}
_CHANNEL_UNAVAILABLE = frozenset(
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

    async def publish(
        self,
        message: RenderedMessage,
        *,
        single_message: bool = False,
        silent: bool = False,
    ) -> None:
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
        await publish_chunks(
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


def telegram_error_reason(response: httpx.Response) -> tuple[str, bool]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if isinstance(payload, dict):
        params = payload.get("parameters")
        if isinstance(params, dict) and type(params.get("migrate_to_chat_id")) is int:
            return "chat-migrated", True
        description = payload.get("description")
        if isinstance(description, str):
            lowered = description.casefold()
            for marker, reason in _DESCRIPTION_MARKERS:
                if marker in lowered:
                    return reason, reason in _CHANNEL_UNAVAILABLE
    reason = _STATUS_REASONS.get(response.status_code, "api-error")
    return reason, reason in _CHANNEL_UNAVAILABLE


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
        self._visible_length = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        if self._visible_length == self._limit:
            self._finish_chunk()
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
            available = self._limit - self._visible_length
            if available == 0:
                self._finish_chunk()
                available = self._limit
            if len(data) <= available:
                self._parts.append(data)
                self._visible_length += len(data)
                return
            split_at = data.rfind("\n", 0, available + 1)
            cut = split_at if split_at > 0 else available
            self._parts.append(data[:cut])
            self._visible_length += cut
            data = data[cut:]
            self._finish_chunk()

    def handle_entityref(self, name: str) -> None:
        self._append_entity(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self._append_entity(f"&#{name};")

    def finish(self) -> tuple[str, ...]:
        self._finish_chunk()
        return tuple(self._chunks)

    def _append_entity(self, value: str) -> None:
        if self._visible_length == self._limit:
            self._finish_chunk()
        self._parts.append(value)
        self._visible_length += 1

    def _finish_chunk(self) -> None:
        if self._visible_length == 0:
            return
        closing = (f"</{tag}>" for tag, _ in reversed(self._open_tags))
        self._chunks.append("".join((*self._parts, *closing)))
        self._parts = [start_tag for _, start_tag in self._open_tags]
        self._visible_length = 0
