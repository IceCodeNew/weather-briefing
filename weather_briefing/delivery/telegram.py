from __future__ import annotations

import logging
from html.parser import HTMLParser
from typing import TYPE_CHECKING

from weather_briefing.api_client import api_call_extensions

from .core import DeliveryProvider, _fail, _fail_delivery, publish_chunks

if TYPE_CHECKING:
    import httpx

    from weather_briefing.models import RenderedMessage, RenderedTextDiagnostics

_LOGGER = logging.getLogger("weather_briefing.publishers")
TELEGRAM_MAX_MESSAGE_LENGTH = 4096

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


def split_message(body: str, limit: int) -> tuple[str, ...]:
    if limit <= 0:
        _fail("Message split limit must be positive")
    if len(body) <= limit:
        return (body,)
    chunker = _TelegramHTMLChunker(limit)
    chunker.feed(body)
    chunker.close()
    return chunker.finish() or (body,)


class _TelegramHTMLChunker(HTMLParser):
    def __init__(self, limit: int) -> None:
        super().__init__(convert_charrefs=False)
        self._limit, self._visible = limit, 0
        self._chunks: list[str] = []
        self._parts: list[str] = []
        self._open_tags: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:  # noqa: ARG002
        if self._visible == self._limit:
            self._flush()
        start_tag = self.get_starttag_text() or f"<{tag}>"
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


def telegram_error_reason(response: httpx.Response) -> tuple[str, bool]:
    try:
        payload = response.json()
    except ValueError:
        payload = None
    return _rejection_reason(payload, response.status_code)


def _rejection_reason(payload: object, code: int) -> tuple[str, bool]:
    if isinstance(payload, dict):
        if isinstance(params := payload.get("parameters"), dict) and type(params.get("migrate_to_chat_id")) is int:
            return "chat-migrated", True
        if isinstance(desc := payload.get("description"), str):
            lowered = desc.casefold()
            for marker, reason in _TG_MARKERS:
                if marker in lowered:
                    return reason, reason in _TG_UNAVAILABLE
    reason = _TG_STATUS_REASONS.get(code, "api-error")
    return reason, reason in _TG_UNAVAILABLE


def _validate_send_message(response: httpx.Response) -> tuple[str, bool] | None:
    payload = response.json()
    if isinstance(payload, dict) and payload.get("ok") is False:
        code = payload.get("error_code")
        return _rejection_reason(payload, code if type(code) is int else response.status_code)
    if (
        not isinstance(payload, dict)
        or payload.get("ok") is not True
        or not isinstance(message := payload.get("result"), dict)
        or type(message.get("message_id")) is not int
    ):
        _fail("Telegram response does not confirm message delivery")
    return None


def telegram_delivery(
    client: httpx.AsyncClient, token: str, chat_id: str, diagnostics: RenderedTextDiagnostics | None = None
) -> DeliveryProvider:
    url = f"https://api.telegram.org/bot{token}/sendMessage"

    async def send(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        if single_message and message.visible_length > TELEGRAM_MAX_MESSAGE_LENGTH:
            _fail_delivery("Telegram single message exceeds the platform limit", reason="message-too-long")
        chunks = (message.body,) if single_message else split_message(message.body, TELEGRAM_MAX_MESSAGE_LENGTH)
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
            diagnostics=diagnostics,
            send_chunk=lambda chunk: client.post(
                url,
                json={
                    "chat_id": chat_id,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "link_preview_options": {"is_disabled": True},
                    "disable_notification": silent,
                },
                extensions=api_call_extensions("telegram", "send-message", response_error_handled=True),
            ),
            classify_error=telegram_error_reason,
            validate_response=_validate_send_message,
        )

    return DeliveryProvider("telegram", send, single_message_limit=TELEGRAM_MAX_MESSAGE_LENGTH, diagnostics=diagnostics)
