from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from html import escape, unescape
from typing import TYPE_CHECKING, Literal, NoReturn, Protocol

import httpx
from bs4 import BeautifulSoup

from weather_briefing.api_client import sensitive_logging_enabled
from weather_briefing.i18n import localization_table, match_language
from weather_briefing.models import Article, BriefingResult, RenderedMessage, RenderedTextDiagnostics, SourceDocument

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

_LOGGER = logging.getLogger("weather_briefing.publishers")
FormatMode = Literal["plain", "bark", "telegram"]
_SAFE_REASON = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_BRIEFING_LABELS = localization_table("briefing")


class DeliveryError(RuntimeError):
    def __init__(self, message: str, *, reason: str, channel_unavailable: bool = False) -> None:
        if not isinstance(reason, str) or _SAFE_REASON.fullmatch(reason) is None:
            _fail("Delivery error reason must be a lowercase kebab-case label")
        if not isinstance(channel_unavailable, bool):
            msg = "channel_unavailable must be a bool"
            raise TypeError(msg)
        super().__init__(message)
        self.reason = reason
        self.channel_unavailable = channel_unavailable


def _fail(msg: str, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise ValueError(msg) from cause
    raise ValueError(msg)


def _fail_delivery(msg: str, *, reason: str, channel_unavailable: bool = False) -> NoReturn:
    raise DeliveryError(msg, reason=reason, channel_unavailable=channel_unavailable) from None


def _plain_msg(body: str, *, title: str | None = None) -> RenderedMessage:
    normalized = title.strip() or None if title is not None else None
    return RenderedMessage(body=body, visible_length=len(body) + len(normalized or ""), title=normalized)


def _html_text(value: str) -> str:
    return escape(unescape(value), quote=False)


def _html_msg(body: str) -> RenderedMessage:
    return RenderedMessage(body=body, visible_length=len(BeautifulSoup(body, "html.parser").get_text()))


def render_briefing(  # noqa: C901, PLR0912
    fmt: FormatMode,
    result: BriefingResult,
    reference_articles: tuple[Article, ...],
    context: tuple[SourceDocument, ...],
) -> RenderedMessage:
    lb = _BRIEFING_LABELS[match_language(result.output_language, _BRIEFING_LABELS, "en")]
    raw_refs = {a.id: (a.source_name.strip() or a.source_id, a.url) for a in reference_articles}
    raw_refs.update({d.id: (d.name, d.url) for d in context})
    footer: str | None = None
    if fmt == "telegram":
        refs = {
            sid: f'<a href="{escape(url, quote=True)}">{_html_text(name)}</a>' for sid, (name, url) in raw_refs.items()
        }
        sep = lb["html_source_separator"]
    elif fmt == "bark":
        ordered = list(result.headline_source_ids)
        for group in (result.conclusions, result.active_warnings, result.disaster_tracking, result.advice):
            for item in group:
                ordered.extend(item.source_ids)
        refs, by_name, foot_lines = {}, {}, []
        for sid in dict.fromkeys(ordered):
            name = " ".join(raw_refs[sid][0].split()) or sid
            if (tag := by_name.get(name.casefold())) is None:
                tag = f"[{len(by_name) + 1}]"
                by_name[name.casefold()] = tag
                foot_lines.append(f"{tag} {name}")
            refs[sid] = tag
        footer, sep = "\n".join(foot_lines), ""
    else:
        refs = {sid: f"{name}: {url}" for sid, (name, url) in raw_refs.items()}
        sep = lb["plain_source_separator"]

    def attr(sids: tuple[str, ...]) -> str:
        joined = sep.join(dict.fromkeys(refs[s] for s in sids))
        return joined if fmt == "bark" else lb["attribution"].format(sources=joined)

    is_html, compact = fmt == "telegram", fmt == "bark"
    txt = _html_text if is_html else (lambda s: s)
    bullet = "• " if is_html else ("" if compact else "- ")
    bold = (lambda s: f"<b>{s}</b>") if is_html else (lambda s: s)
    headline = f"{bold(txt(result.headline))} {attr(result.headline_source_ids)}"
    lines: list[str] = [] if compact else [headline, ""]
    sections = (
        (
            None if compact else lb["weather"],
            [f"{bullet}{txt(i.text)} {attr(i.source_ids)}" for i in result.conclusions],
        ),
        (
            lb["warnings"],
            [
                f"{bullet}{bold(txt(w.title) + lb['status_open'] + txt(w.status) + lb['status_close'])}"
                f"{lb['detail_separator']}{txt(w.detail)} {attr(w.source_ids)}"
                for w in result.active_warnings
            ],
        ),
        (lb["disasters"], [f"{bullet}{txt(i.text)} {attr(i.source_ids)}" for i in result.disaster_tracking]),
        (lb["advice"], [f"{bullet}{txt(i.text)} {attr(i.source_ids)}" for i in result.advice]),
    )
    for heading, items in sections:
        if not items:
            continue
        if heading is not None:
            lines.append(bold(txt(heading)))
            if not compact:
                lines.append("")
        lines.extend(items)
        if not compact:
            lines.append("")
    if footer is not None:
        lines.append(footer)
    body = "\n".join(lines).strip()
    return _html_msg(body) if is_html else _plain_msg(body, title=headline.strip() if compact else None)


def render_pair(fmt: FormatMode, title: str, body: str) -> RenderedMessage:
    if fmt == "telegram":
        return _html_msg(f"<b>{_html_text(title)}</b>\n\n{_html_text(body)}")
    return _plain_msg(body.strip(), title=title) if fmt == "bark" else _plain_msg(f"{title}\n\n{body}")


def split_plain_message(body: str, limit: int) -> tuple[str, ...]:
    if limit <= 0:
        _fail("Message split limit must be positive")
    if not body or len(body) <= limit:
        return (body,)
    chunks, remaining = [], body
    while len(remaining) > limit:
        earliest = len(remaining) - (math.ceil(len(remaining) / limit) - 1) * limit
        if (nl := remaining.rfind("\n", earliest, limit + 1)) >= earliest:
            chunks.append(remaining[:nl])
            remaining = remaining[nl + 1 :]
        else:
            chunks.append(remaining[:limit])
            remaining = remaining[limit:]
    if remaining:
        chunks.append(remaining)
    return tuple(chunks)


async def publish_chunks(  # noqa: PLR0913
    platform: str,
    chunks: tuple[str, ...],
    visible_length: int,
    *,
    title: str | None = None,
    diagnostics: RenderedTextDiagnostics | None = None,
    send_chunk: Callable[[str], Awaitable[httpx.Response]],
    classify_error: Callable[[httpx.Response], tuple[str, bool]],
    validate_response: Callable[[httpx.Response], tuple[str, bool] | None] | None = None,
) -> None:
    title_len = len(title or "")
    for idx, chunk in enumerate(chunks, start=1):
        if sensitive_logging_enabled(diagnostics, _LOGGER, "Rendered text"):
            stage = f"{platform.lower()}-chunk-{idx}-of-{len(chunks)}"
            if title is not None:
                _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s title=%r body=%r", stage, title, chunk)
            else:
                _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s body=%r", stage, chunk)
        payload_len, status_code = title_len + len(chunk), 0
        try:
            response = await send_chunk(chunk)
            status_code = response.status_code
            response.raise_for_status()
            rejection = validate_response(response) if validate_response is not None else None
        except httpx.HTTPStatusError as exc:
            status_code = exc.response.status_code
            rejection = classify_error(exc.response)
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
            _fail_delivery(f"{platform} delivery failed (request-error)", reason="request-error")
        except ValueError:
            _LOGGER.warning(
                "%s delivery returned an invalid success response index=%d/%d status_code=%d",
                platform,
                idx,
                len(chunks),
                status_code,
            )
            _fail_delivery(f"{platform} delivery failed (invalid-response)", reason="invalid-response")
        if rejection is not None:
            reason, unavailable = rejection
            _LOGGER.warning(
                "%s delivery rejected index=%d/%d message_visible_characters=%d payload_characters=%d "
                "status_code=%d reason=%s",
                platform,
                idx,
                len(chunks),
                visible_length,
                payload_len,
                status_code,
                reason,
            )
            _fail_delivery(f"{platform} delivery failed ({reason})", reason=reason, channel_unavailable=unavailable)
        _LOGGER.debug("%s chunk accepted: index=%d/%d payload_characters=%d", platform, idx, len(chunks), payload_len)


class MessageSender(Protocol):
    async def __call__(
        self, message: RenderedMessage, *, single_message: bool = False, silent: bool = False
    ) -> None: ...


@dataclass(frozen=True, slots=True)
class DeliveryProvider:
    format_mode: FormatMode
    send: MessageSender
    single_message_limit: int | None = None
    briefing_max_messages: int = 1
    diagnostics: RenderedTextDiagnostics | None = None

    def __post_init__(self) -> None:
        if self.single_message_limit is not None and (
            type(self.single_message_limit) is not int or self.single_message_limit <= 0
        ):
            _fail("single_message_limit must be positive")
        if type(self.briefing_max_messages) is not int or self.briefing_max_messages <= 0:
            _fail("briefing_max_messages must be positive")
        if self.briefing_max_messages > 1 and self.single_message_limit is None:
            _fail("split briefings require a single_message_limit")

    def briefing_limit(self, configured_limit: int) -> int:
        return self.briefing_target(configured_limit) * self.briefing_max_messages

    def briefing_target(self, configured_limit: int) -> int:
        return (
            configured_limit if self.single_message_limit is None else min(configured_limit, self.single_message_limit)
        )

    def briefing_fits(self, message: RenderedMessage, configured_limit: int | None = None) -> bool:
        if self.single_message_limit is None:
            return configured_limit is None or message.visible_length <= configured_limit
        per_msg = self.single_message_limit if configured_limit is None else self.briefing_target(configured_limit)
        if message.title is None:
            return message.visible_length <= per_msg * self.briefing_max_messages
        body_limit = per_msg - len(message.title)
        return body_limit > 0 and len(split_plain_message(message.body, body_limit)) <= self.briefing_max_messages

    def render_briefing(
        self, result: BriefingResult, reference_articles: tuple[Article, ...], context: tuple[SourceDocument, ...]
    ) -> RenderedMessage:
        return render_briefing(self.format_mode, result, reference_articles, context)

    async def _dispatch(
        self, stage: str, message: RenderedMessage, *, single_message: bool = False, silent: bool = False
    ) -> None:
        if sensitive_logging_enabled(self.diagnostics, _LOGGER, "Rendered text"):
            _LOGGER.debug("Sensitive rendered text diagnostic: stage=%s body=%r", stage, message.body)
        await self.send(message, single_message=single_message, silent=silent)

    async def publish_briefing(self, message: RenderedMessage, *, silent: bool = False) -> None:
        if not self.briefing_fits(message):
            _fail_delivery("Briefing exceeds the delivery limit", reason="message-too-long")
        await self._dispatch("briefing", message, single_message=self.briefing_max_messages == 1, silent=silent)

    async def publish_verbatim(self, article: Article, *, silent: bool = False) -> None:
        message = render_pair(self.format_mode, article.title, article.content)
        _LOGGER.debug(
            "Rendered verbatim message: visible_characters=%d payload_characters=%d",
            message.visible_length,
            len(message.body) + len(message.title or ""),
        )
        await self._dispatch("verbatim", message, silent=silent)

    async def publish_alert(self, title: str, body: str) -> None:
        await self._dispatch("alert", render_pair(self.format_mode, title, body))


def stdout_delivery(diagnostics: RenderedTextDiagnostics | None = None) -> DeliveryProvider:
    async def send(message: RenderedMessage, *, single_message: bool = False, silent: bool = False) -> None:
        del single_message, silent
        print(message.body)  # noqa: T201

    return DeliveryProvider("plain", send, diagnostics=diagnostics)
