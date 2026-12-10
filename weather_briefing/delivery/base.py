from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

import httpx

from weather_briefing.models import RenderedTextDiagnostics  # noqa: TC001
from weather_briefing.registries import PublisherName

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from weather_briefing.config import Settings
    from weather_briefing.models import Article, BriefingResult, RenderedMessage, SourceDocument

    from .renderers import MessageRenderer

_LOGGER = logging.getLogger("weather_briefing.publishers")
_SAFE_DELIVERY_REASON = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")

BARK_MAX_MESSAGE_LENGTH = 650
BARK_DEFAULT_LLM_MAX_OUTPUT_TOKENS = 4096
BARK_NOTIFICATION_LEVEL = "timeSensitive"


class Publisher(Protocol):
    async def publish(
        self,
        message: RenderedMessage,
        *,
        single_message: bool = False,
        silent: bool = False,
    ) -> None: ...


class StdoutPublisher:
    async def publish(
        self,
        message: RenderedMessage,
        *,
        single_message: bool = False,
        silent: bool = False,
    ) -> None:
        del single_message, silent
        print(message.body)  # noqa: T201


class DeliveryError(RuntimeError):
    def __init__(self, message: str, *, reason: str, channel_unavailable: bool = False) -> None:
        if not isinstance(reason, str) or _SAFE_DELIVERY_REASON.fullmatch(reason) is None:
            msg = "Delivery error reason must be a lowercase kebab-case label"
            raise ValueError(msg)
        if not isinstance(channel_unavailable, bool):
            msg = "channel_unavailable must be a bool"
            raise TypeError(msg)
        super().__init__(message)
        self.reason = reason
        self.channel_unavailable = channel_unavailable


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
        if self.single_message_limit is None:
            return configured_limit
        return min(configured_limit, self.single_message_limit) * self.briefing_max_messages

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
        log_rendered_text(self.diagnostics, "briefing", message.body)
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
        log_rendered_text(self.diagnostics, "verbatim", message.body)
        await self.publisher.publish(message, silent=silent)

    async def publish_alert(self, title: str, body: str) -> None:
        message = self.renderer.render_alert(title, body)
        log_rendered_text(self.diagnostics, "alert", message.body)
        await self.publisher.publish(message)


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
        newline_at = remaining.rfind("\n", earliest, limit + 1)
        if newline_at >= earliest:
            chunks.append(remaining[:newline_at])
            remaining = remaining[newline_at + 1 :]
        else:
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


def log_rendered_text(diagnostics: RenderedTextDiagnostics | None, stage: str, body: str) -> None:
    if rendered_text_logging_enabled(diagnostics):
        _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s body=%r", stage, body)


def rendered_text_logging_enabled(diagnostics: RenderedTextDiagnostics | None) -> bool:
    if diagnostics is None:
        return False
    try:
        enabled = diagnostics.rendered_text_logging_enabled()
    except Exception:
        _LOGGER.warning("Rendered text diagnostic state check failed", exc_info=True)
        return False
    return enabled and _LOGGER.isEnabledFor(logging.DEBUG)


async def publish_chunks(  # noqa: PLR0913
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
    log_text = rendered_text_logging_enabled(diagnostics)
    title_len = len(title or "")
    for index, chunk in enumerate(chunks, start=1):
        if log_text:
            stage = f"{platform.lower()}-chunk-{index}-of-{len(chunks)}"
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
                index,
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
                index,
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
                index,
                len(chunks),
                response.status_code if response is not None else 0,
            )
            msg = f"{platform} delivery failed (invalid-response)"
            raise DeliveryError(msg, reason="invalid-response") from None
        _LOGGER.debug("%s chunk accepted: index=%d/%d payload_characters=%d", platform, index, len(chunks), payload_len)


def delivery_provider(
    settings: Settings,
    client: httpx.AsyncClient,
    diagnostics: RenderedTextDiagnostics | None = None,
    *,
    publisher: str | None = None,
) -> DeliveryProvider:
    from .bark import BarkPublisher  # noqa: PLC0415
    from .renderers import BarkTextRenderer, PlainTextRenderer, TelegramHTMLRenderer  # noqa: PLC0415
    from .telegram import TelegramPublisher  # noqa: PLC0415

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
