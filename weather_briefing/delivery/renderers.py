from __future__ import annotations

from html import escape, unescape
from typing import TYPE_CHECKING, Protocol, TypeVar

from bs4 import BeautifulSoup

from weather_briefing.languages import LanguageSupport
from weather_briefing.localization import localization_table
from weather_briefing.models import (
    Advice,
    Article,
    BriefingResult,
    Conclusion,
    RenderedMessage,
    SourceDocument,
    WeatherWarning,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping

_ItemT = TypeVar("_ItemT")

_BRIEFING_LABELS = localization_table("briefing")
_BRIEFING_LANGUAGE_SUPPORT = LanguageSupport(default="en", supported=tuple(_BRIEFING_LABELS))


class MessageRenderer(Protocol):
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage: ...
    def render_verbatim(self, article: Article) -> RenderedMessage: ...
    def render_alert(self, title: str, body: str) -> RenderedMessage: ...


def briefing_labels(language: str) -> Mapping[str, str]:
    return _BRIEFING_LABELS[_BRIEFING_LANGUAGE_SUPPORT.match(language)]


def _article_source_name(article: Article) -> str:
    return article.source_name.strip() or article.source_id


def _ordered_source_ids(result: BriefingResult) -> list[str]:
    ordered = list(result.headline_source_ids)
    for items in (result.conclusions, result.active_warnings, result.disaster_tracking, result.advice):
        for item in items:
            ordered.extend(item.source_ids)
    return list(dict.fromkeys(ordered))


def _plain_attribution(
    source_ids: tuple[str, ...],
    refs: dict[str, str],
    labels: Mapping[str, str],
    *,
    numbered: bool,
) -> str:
    values = tuple(dict.fromkeys(refs[sid] for sid in source_ids))
    if numbered:
        return "".join(values)
    return labels["attribution"].format(sources=labels["plain_source_separator"].join(values))


def _plain_message(body: str, *, title: str | None = None) -> RenderedMessage:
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

    def add_section(heading: str | None, items: tuple[_ItemT, ...], render_fn: Callable[[_ItemT], str]) -> None:
        if not items:
            return
        if heading is not None:
            lines.append(format_heading(heading))
            if not compact:
                lines.append("")
        lines.extend(render_fn(item) for item in items)
        if not compact:
            lines.append("")

    add_section(labels["weather"] if include_weather_heading else None, result.conclusions, format_item)
    add_section(labels["warnings"], result.active_warnings, format_warning)
    add_section(labels["disasters"], result.disaster_tracking, format_item)
    add_section(labels["advice"], result.advice, format_item)
    return lines


class PlainTextRenderer:
    def __init__(self, *, include_source_urls: bool = True, number_sources: bool = False) -> None:
        self._include_source_urls = include_source_urls
        self._number_sources = number_sources

    def _source_refs(self, articles: tuple[Article, ...], context: tuple[SourceDocument, ...]) -> dict[str, str]:
        def fmt(name: str, url: str) -> str:
            return f"{name}: {url}" if self._include_source_urls else name

        refs = {a.id: fmt(_article_source_name(a), a.url) for a in articles}
        refs.update({d.id: fmt(d.name, d.url) for d in context})
        return refs

    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        refs = self._source_refs(reference_articles, context)
        footer = None
        if self._number_sources:
            sids = _ordered_source_ids(result)
            numbered = {sid: f"[{i}]" for i, sid in enumerate(sids, start=1)}
            source_list = labels["plain_source_separator"].join(f"{numbered[sid]} {refs[sid]}" for sid in sids)
            footer = f"{labels['sources']}{labels['detail_separator']}{source_list}"
            refs = numbered

        def attr(sids: tuple[str, ...]) -> str:
            return _plain_attribution(sids, refs, labels, numbered=self._number_sources)

        lines = [f"{result.headline} {attr(result.headline_source_ids)}", ""]
        lines.extend(
            _format_sections(
                result,
                labels,
                format_heading=lambda h: h,
                format_item=lambda item: f"- {item.text} {attr(item.source_ids)}",
                format_warning=lambda w: (
                    f"- {w.title}{labels['status_open']}{w.status}{labels['status_close']}"
                    f"{labels['detail_separator']}{w.detail} {attr(w.source_ids)}"
                ),
            )
        )
        if footer is not None:
            lines.append(footer)
        return _plain_message("\n".join(lines).strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _plain_message(f"{article.title}\n\n{article.content}")

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _plain_message(f"{title}\n\n{body}")


class BarkTextRenderer(PlainTextRenderer):
    def __init__(self) -> None:
        super().__init__(include_source_urls=False, number_sources=True)

    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        refs = self._source_refs(reference_articles, context)
        numbered: dict[str, str] = {}
        by_name: dict[str, str] = {}
        source_lines: list[str] = []
        for sid in _ordered_source_ids(result):
            name = " ".join(refs[sid].split()) or sid
            key = name.casefold()
            tag = by_name.get(key)
            if tag is None:
                tag = f"[{len(by_name) + 1}]"
                by_name[key] = tag
                source_lines.append(f"{tag} {name}")
            numbered[sid] = tag

        def attr(sids: tuple[str, ...]) -> str:
            return _plain_attribution(sids, numbered, labels, numbered=True)

        title = f"{result.headline} {attr(result.headline_source_ids)}"
        lines = _format_sections(
            result,
            labels,
            format_heading=lambda h: h,
            format_item=lambda item: f"{item.text} {attr(item.source_ids)}",
            format_warning=lambda w: (
                f"{w.title}{labels['status_open']}{w.status}{labels['status_close']}"
                f"{labels['detail_separator']}{w.detail} {attr(w.source_ids)}"
            ),
            compact=True,
            include_weather_heading=False,
        )
        lines.append("\n".join(source_lines))
        return _plain_message("\n".join(lines).strip(), title=title.strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _plain_message(article.content.strip(), title=article.title)

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _plain_message(body.strip(), title=title)


def _html_text(value: str) -> str:
    return escape(unescape(value), quote=False)


def _html_link(url: str, label: str) -> str:
    return f'<a href="{escape(url, quote=True)}">{_html_text(label)}</a>'


def _html_message(body: str) -> RenderedMessage:
    return RenderedMessage(body=body, visible_length=len(BeautifulSoup(body, "html.parser").get_text()))


class TelegramHTMLRenderer:
    def render_briefing(
        self,
        result: BriefingResult,
        reference_articles: tuple[Article, ...],
        context: tuple[SourceDocument, ...],
    ) -> RenderedMessage:
        labels = briefing_labels(result.output_language)
        links = {a.id: _html_link(a.url, _article_source_name(a)) for a in reference_articles}
        links.update({d.id: _html_link(d.url, d.name) for d in context})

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
                format_item=lambda item: f"• {_html_text(item.text)} {attr(item.source_ids)}",
                format_warning=lambda w: (
                    f"• <b>{_html_text(w.title)}{labels['status_open']}"
                    f"{_html_text(w.status)}{labels['status_close']}</b>"
                    f"{labels['detail_separator']}{_html_text(w.detail)} {attr(w.source_ids)}"
                ),
            )
        )
        return _html_message("\n".join(lines).strip())

    def render_verbatim(self, article: Article) -> RenderedMessage:
        return _html_message(f"<b>{_html_text(article.title)}</b>\n\n{_html_text(article.content)}")

    def render_alert(self, title: str, body: str) -> RenderedMessage:
        return _html_message(f"<b>{_html_text(title)}</b>\n\n{_html_text(body)}")
