from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from importlib import resources
from typing import TYPE_CHECKING

import pendulum

from .delivery import DeliveryError, DeliveryProvider
from .history import HistoricalContextOverflow, bounded_context_history, context_budget_fingerprints
from .llm import LLMError, LLMProvider, LLMRequestError, parse_result, serialize_llm_payload
from .models import (
    AdviceTopic,
    AirQualityTimeKind,
    Article,
    BriefingResult,
    FeedConfig,
    ResolvedLocation,
    SourceDocument,
)
from .time_utils import require_aware_datetime
from .weather import CapabilityProviderSet, WeatherContextProvider, snapshot_to_documents

if TYPE_CHECKING:
    from collections.abc import Callable

    from .config import Settings
    from .persistence import SQLiteStateStore
    from .sources import RSSSource

_LOGGER = logging.getLogger("weather_briefing.service")
_CURRENT_DOCUMENT_MAX_LAG_HOURS = 2
_DATA = resources.files("weather_briefing.data")
SYSTEM_PROMPT = _DATA.joinpath("system_prompt.txt").read_text("utf-8")
WEATHER_NOTIFICATION_PROMPT = _DATA.joinpath("notification_weather.txt").read_text("utf-8")


async def _collect_rss_articles(
    feeds: tuple[FeedConfig, ...], source: RSSSource, state: SQLiteStateStore, now: pendulum.DateTime
) -> tuple[Article, ...]:
    _LOGGER.debug("Fetching %d RSS feed(s)", len(feeds))
    results = await asyncio.gather(*(source.fetch(cfg) for cfg in feeds), return_exceptions=True)
    fetched: list[tuple[Article, ...]] = []
    pending_cancel: BaseException | None = None
    for result, cfg in zip(results, feeds, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                pending_cancel = pending_cancel or result
                continue
            _LOGGER.warning("RSS source %s failed: %s", cfg.id, result)
            fetched.append(())
            state.record_source_check(cfg.id, now, None)
            state.record_rss_fetch_failure(cfg.id)
        else:
            fetched.append(result)
            state.record_source_check(cfg.id, now, max((a.published_at for a in result), default=None))
            state.record_rss_fetch_success(cfg.id)
    if pending_cancel is not None:
        raise pending_cancel
    articles = tuple(a for group in fetched for a in group)
    _LOGGER.info("Fetched %d article(s) from %d feed(s)", len(articles), len(fetched))
    return articles


async def _collect_weather_documents(
    provider: WeatherContextProvider | CapabilityProviderSet | None,
    location: ResolvedLocation,
    forecast_date: pendulum.Date | None,
) -> tuple[SourceDocument, ...]:
    if provider is None:
        return ()
    snapshots = (
        await provider.fetch_all(location.latitude, location.longitude, forecast_date=forecast_date)
        if isinstance(provider, CapabilityProviderSet)
        else (await provider.fetch(location.latitude, location.longitude, forecast_date=forecast_date),)
    )
    timed: list[tuple[SourceDocument, pendulum.DateTime | None]] = []
    for snap in snapshots:
        weather_at = require_aware_datetime(
            snap.observed_at, context=f"Weather snapshot {snap.source_id} observation time"
        )
        times: dict[str, pendulum.DateTime] = {snap.source_id: weather_at}
        if (aq := snap.air_quality) is not None and aq.time_kind is AirQualityTimeKind.OBSERVATION:
            times[aq.source_id] = (
                require_aware_datetime(aq.effective_at, context=f"Air-quality snapshot {aq.source_id} observation time")
                if aq.effective_at is not None
                else weather_at
            )
        if (allergen := snap.allergen) is not None:
            times[allergen.source_id] = (
                require_aware_datetime(
                    allergen.observed_at, context=f"Allergen snapshot {allergen.source_id} observation time"
                )
                if allergen.observed_at is not None
                else weather_at
            )
        timed.extend((doc, times.get(doc.id)) for doc in snapshot_to_documents(snap))
    if forecast_date is not None:
        return tuple(doc for doc, _ in timed)
    latest = max(t for _, t in timed if t is not None)
    earliest = latest.subtract(hours=_CURRENT_DOCUMENT_MAX_LAG_HOURS)
    retained = []
    for doc, obs in timed:
        if obs is not None and obs < earliest:
            _LOGGER.info(
                "Discarding stale current document source_id=%s observed_at=%s latest_time=%s max_lag_hours=%d",
                doc.id,
                obs.to_iso8601_string(),
                latest.to_iso8601_string(),
                _CURRENT_DOCUMENT_MAX_LAG_HOURS,
            )
        else:
            retained.append(doc)
    return tuple(retained)


def _article_dict(a: Article, *, include_body: bool = True) -> dict[str, object]:
    base: dict[str, object] = {
        "source_id": a.id,
        "publisher": a.source_name,
        "title": a.title,
        "published_at": a.published_at.isoformat(),
        "verbatim": a.is_verbatim,
    }
    return {**base, "url": a.url, "content": a.content} if include_body else base


class BriefingService:
    def __init__(  # noqa: PLR0913
        self,
        *,
        settings: Settings,
        location: ResolvedLocation,
        state: SQLiteStateStore,
        rss_source: RSSSource,
        llm: LLMProvider,
        delivery: DeliveryProvider,
        ops_delivery: DeliveryProvider,
        weather_context_provider: WeatherContextProvider | CapabilityProviderSet | None = None,
    ) -> None:
        self._settings, self._location, self._state, self._rss_source = settings, location, state, rss_source
        self._llm, self._delivery, self._ops_delivery = llm, delivery, ops_delivery
        self._weather_context_provider = weather_context_provider

    async def run(
        self,
        kind: str,
        now: pendulum.DateTime | None = None,
        *,
        forecast_date: pendulum.Date | None = None,
        force_publish: bool = False,
        silent: bool = False,
    ) -> str | None:
        current_time = require_aware_datetime(now or pendulum.now(self._settings.timezone), context="Briefing run time")
        if forecast_date is not None and kind != "forecast":
            msg = "Forecast date is only supported in forecast mode"
            raise ValueError(msg)
        try:
            body = await self._run(
                kind, current_time, forecast_date=forecast_date, force_publish=force_publish, silent=silent
            )
        except Exception as exc:
            exc.add_note("Briefing run failed")
            await self._handle_run_failure(exc, current_time)
            raise
        self._state.record_success(
            current_time,
            history_hours=self._settings.history_hours,
            warning_retention_hours=self._settings.warning_retention_hours,
        )
        return body

    async def _handle_run_failure(self, exc: Exception, current_time: pendulum.DateTime) -> None:
        try:
            self._state.record_failure()
        except Exception as record_error:  # noqa: BLE001
            exc.add_note("Failure state could not be recorded")
            _LOGGER.error("Failed to record briefing failure: %s", type(record_error).__name__)  # noqa: TRY400
            return
        try:
            if not self._state.task_failure_requires_alert():
                return
            if isinstance(exc, DeliveryError) and exc.channel_unavailable and self._ops_delivery is self._delivery:
                _LOGGER.info("Failure alert skipped reason=delivery-channel-unavailable original_reason=%s", exc.reason)
                return
            await self._ops_delivery.publish_alert(
                "Weather briefing task failed",
                "The task failed. Check the application logs, weather APIs, and private source configuration.",
            )
            self._state.mark_task_failure_alerted(current_time)
        except Exception:
            _LOGGER.exception("Failed to publish or record briefing failure alert")

    async def _run(  # noqa: C901, PLR0915
        self,
        kind: str,
        now: pendulum.DateTime,
        *,
        forecast_date: pendulum.Date | None,
        force_publish: bool,
        silent: bool,
    ) -> str | None:
        await self._deliver_pending_verbatim()
        feeds = tuple(f for f in self._settings.feeds if not f.location_ids or self._location.id in f.location_ids)
        all_articles = await _collect_rss_articles(feeds, self._rss_source, self._state, now)
        await self._check_rss_health(feeds, now)

        today = now.in_timezone(self._settings.timezone).start_of("day")
        tomorrow, yesterday = today.add(days=1), today.subtract(days=1)
        todays = tuple(a for a in all_articles if today <= a.published_at < tomorrow)
        feeds_by_id = {cfg.id: cfg for cfg in feeds}
        bootstrap_cands = tuple(
            a
            for a in all_articles
            if kind == "forecast"
            and yesterday <= a.published_at < today
            and (cfg := feeds_by_id.get(a.source_id)) is not None
            and (a.is_verbatim or any(p in a.title for p in cfg.forecast_title_patterns))
        )
        deferred = self._state.pending_articles()
        deferred_ids = {a.id for a in deferred}
        known = self._state.known_article_ids(tuple(a.id for a in (*todays, *bootstrap_cands)))
        new_articles = tuple(a for a in todays if a.id not in known and a.id not in deferred_ids)
        bootstrap = tuple(a for a in bootstrap_cands if a.id not in known and a.id not in deferred_ids)
        unpublished = tuple({a.id: a for a in (*deferred, *new_articles, *bootstrap)}.values())

        context = await _collect_weather_documents(self._weather_context_provider, self._location, forecast_date)
        bounded = bounded_context_history(
            self._state.recent_context_documents(now, self._settings.history_hours),
            max_documents=self._settings.llm_history_max_documents,
            max_characters=self._settings.llm_history_max_characters,
        )
        await self._publish_context_budget_alert(bounded.overflows, now)
        ref_context = tuple({d.id: d for d in (*bounded.documents, *context)}.values())
        active_warnings = self._state.active_warnings(now, self._settings.warning_retention_hours)
        if not unpublished and not context and not active_warnings:
            _LOGGER.info("Skipping briefing: no new articles, context, or warnings")
            return None

        hist_articles = tuple(
            {a.id: a for a in (*self._state.recent_articles(now, self._settings.history_hours), *bootstrap)}.values()
        )
        source_articles = tuple({a.id: a for a in (*hist_articles, *unpublished)}.values())
        active_warning_ids = {w.id for w in active_warnings}
        advice_topics = (
            (AdviceTopic.CLOTHING, AdviceTopic.DEHUMIDIFICATION, AdviceTopic.EXERCISE, AdviceTopic.MASK)
            + ((AdviceTopic.ALLERGEN,) if any(d.has_allergen_information for d in context) else ())
            if kind == "forecast"
            else ()
        )
        briefing_limit = self._delivery.briefing_limit(self._settings.briefing_max_characters)
        recent_briefings = self._state.recent_briefings(now, self._settings.history_hours)
        payload: dict[str, object] = {
            "mode": kind,
            "output_language": self._location.summary_language,
            "now": now.isoformat(),
            "forecast_date": str(forecast_date or today.date()),
            "region": self._location.name,
            "location_scope": {
                "full_name": self._location.name,
                **(
                    {"administrative_area": self._location.administrative_area}
                    if self._location.administrative_area
                    else {}
                ),
                **({"country_code": self._location.country_code} if self._location.country_code else {}),
            },
            "new_articles": [_article_dict(a) for a in new_articles],
            "deferred_articles": [_article_dict(a) for a in deferred],
            "historical_articles": [_article_dict(a) for a in hist_articles if kind == "forecast" or a.is_verbatim],
            "context_documents": [
                {"source_id": d.id, "name": d.name, "url": d.url, "language": d.language, "content": d.content}
                for d in context
            ],
            "recent_context_documents": bounded.payload,
            "recent_briefings": [
                {
                    "mode": b.kind,
                    "published_at": b.published_at.in_timezone(self._settings.timezone).isoformat(),
                    "body": b.body,
                }
                for b in recent_briefings
            ],
            "currently_active_warnings": [
                {
                    "id": w.id,
                    "title": w.title,
                    "status": w.status,
                    "detail": w.detail,
                    "source_ids": w.source_ids,
                    "last_confirmed_at": w.last_confirmed_at.isoformat(),
                }
                for w in active_warnings
            ],
            "allowed_resolved_warning_ids": sorted(active_warning_ids),
            "output_constraints": {
                "briefing_target_characters": self._delivery.briefing_target(self._settings.briefing_max_characters),
                "briefing_max_characters": briefing_limit,
                "llm_max_output_tokens": self._settings.llm_max_output_tokens,
            },
            "required_advice_topics": [t.value for t in advice_topics],
        }
        if _LOGGER.isEnabledFor(logging.DEBUG):
            _LOGGER.debug("LLM payload prepared: serialized_characters=%d", len(serialize_llm_payload(payload)))

        allergen_sids = {d.id for d in context if d.has_allergen_information}
        valid_sids = {a.id for a in source_articles} | {d.id for d in ref_context}

        def validate_candidate(candidate: BriefingResult) -> None:
            rendered = self._delivery.render_briefing(candidate, source_articles, ref_context)
            if kind == "briefing" and candidate.advice:
                msg = "briefing must not repeat lifestyle advice"
                raise LLMError(msg)
            if missing := set(advice_topics) - {item.topic for item in candidate.advice}:
                msg = f"forecast advice is missing required topics: {', '.join(sorted(t.value for t in missing))}"
                raise LLMError(msg)
            if any(
                item.topic is AdviceTopic.ALLERGEN and allergen_sids.isdisjoint(item.source_ids)
                for item in candidate.advice
            ):
                msg = "allergen advice must cite a current allergen-capable source"
                raise LLMError(msg)
            if not self._delivery.briefing_fits(rendered, self._settings.briefing_max_characters):
                msg = (
                    f"briefing has {rendered.visible_length} visible characters; "
                    f"limit is {briefing_limit}; rendered fields do not fit the delivery chunks"
                )
                raise LLMError(msg)

        result = await self._summarize_validated(payload, now, valid_sids, active_warning_ids, validate_candidate)
        if unknown_resolved := set(result.resolved_warning_ids) - active_warning_ids:
            _LOGGER.warning(
                "Ignoring %d distinct resolved warning ID(s) that are not currently active", len(unknown_resolved)
            )
            filtered = tuple(wid for wid in result.resolved_warning_ids if wid in active_warning_ids)
            result = replace(
                result,
                resolved_warning_ids=filtered,
                raw_payload={**result.raw_payload, "resolved_warning_ids": list(filtered)},
            )
        if kind == "forecast" or (force_publish and not silent):
            should_notify = True
        else:
            prev = next((b for b in reversed(recent_briefings) if b.kind == "briefing"), None)
            prev_briefing = (
                prev.notification_payload
                if prev is not None and prev.notification_payload is not None
                else (
                    {
                        "mode": prev.kind,
                        "published_at": prev.published_at.in_timezone(self._settings.timezone).isoformat(),
                        "body": prev.body,
                    }
                    if prev is not None
                    else None
                )
            )
            should_notify = await self._llm.decide_notification(
                WEATHER_NOTIFICATION_PROMPT,
                {
                    "mode": kind,
                    "now": now.isoformat(),
                    "forecast_date": str(forecast_date or today.date()),
                    "location_scope": payload["location_scope"],
                    "new_articles": [_article_dict(a, include_body=False) for a in new_articles],
                    "deferred_articles": [_article_dict(a, include_body=False) for a in deferred],
                    "previous_briefing": prev_briefing,
                    "previous_active_warnings": [
                        {
                            "id": w.id,
                            "title": w.title,
                            "status": w.status,
                            "last_confirmed_at": w.last_confirmed_at.isoformat(),
                        }
                        for w in active_warnings
                    ],
                    "candidate_message": result.raw_payload,
                },
            )
        skip = kind == "briefing" and not should_notify and not force_publish
        if skip:
            _LOGGER.info("Briefing skipped: notification policy returned should_notify=False")
            body, publish_silently = None, False
        else:
            message = self._delivery.render_briefing(result, source_articles, ref_context)
            publish_silently = silent and kind == "briefing" and not should_notify
            await self._delivery.publish_briefing(message, silent=publish_silently)
            body = message.body
        self._state.commit_result(
            kind=kind,
            body=body,
            articles=unpublished,
            context_documents=context,
            active_warnings=result.active_warnings,
            resolved_warning_ids=result.resolved_warning_ids,
            recorded_at=now,
            verbatim_silent=publish_silently,
            notification_payload=None if skip else result.raw_payload,
        )
        if not skip:
            await self._deliver_pending_verbatim()
        return body

    async def _summarize_validated(
        self,
        payload: dict[str, object],
        now: pendulum.DateTime,
        valid_source_ids: set[str],
        active_warning_ids: set[str],
        validator: Callable[[BriefingResult], None],
    ) -> BriefingResult:
        instructions, last_error = SYSTEM_PROMPT, None
        current_payload: dict[str, object] = payload
        max_attempts = self._settings.llm_max_attempts
        for attempt in range(max_attempts):
            raw: dict[str, object] | None = None
            try:
                _LOGGER.debug("LLM summarization attempt %d/%d", attempt + 1, max_attempts)
                raw = await self._llm.summarize(instructions, current_payload)
                result = replace(
                    parse_result(raw, now, valid_source_ids), output_language=self._location.summary_language
                )
                validator(result)
            except LLMRequestError:
                raise
            except LLMError as exc:
                last_error = exc
                _LOGGER.debug("LLM validation failure (attempt %d/%d): %s", attempt + 1, max_attempts, exc)
                if attempt + 1 < max_attempts:
                    instructions = f"{SYSTEM_PROMPT}\n上一版 JSON 未通过验证。请只修复契约错误：{exc}"  # noqa: RUF001
                    current_payload = {
                        "original_input": payload,
                        "allowed_source_ids": sorted(valid_source_ids),
                        "allowed_resolved_warning_ids": sorted(active_warning_ids),
                        **({"previous_invalid_response": raw} if raw is not None else {}),
                    }
            else:
                return result
        msg = "LLM output validation failed after configured attempts"
        raise LLMError(msg) from last_error

    async def _check_rss_health(self, feeds: tuple[FeedConfig, ...], now: pendulum.DateTime) -> None:
        feed_ids = tuple(cfg.id for cfg in feeds)
        if failed := self._state.rss_sources_requiring_failure_alert(feed_ids, self._settings.rss_failure_threshold):
            await self._try_alert(
                "Weather RSS sources repeatedly failed",
                f"The following RSS sources failed for at least {self._settings.rss_failure_threshold} "
                f"consecutive scheduled runs: {', '.join(failed)}",
                lambda: self._state.mark_rss_failure_alerted(tuple(failed), now),
            )
        if stale := self._state.stale_sources_requiring_alert(feed_ids, now, self._settings.rss_stale_hours):
            _LOGGER.warning("Stale RSS source(s): %s", ", ".join(stale))
            await self._try_alert(
                "Weather RSS sources have not updated",
                f"The following sources have no new articles within the configured "
                f"{self._settings.rss_stale_hours}-hour threshold: {', '.join(stale)}",
                lambda: self._state.mark_stale_sources_alerted(tuple(stale), now),
            )

    async def _try_alert(self, title: str, body: str, on_sent: Callable[[], None]) -> None:
        try:
            await self._ops_delivery.publish_alert(title, body)
            on_sent()
        except Exception:
            _LOGGER.exception("Failed to publish or record RSS health alert")

    async def _deliver_pending_verbatim(self) -> None:
        for delivery in self._state.pending_verbatim_deliveries():
            article = delivery.article
            await self._delivery.publish_verbatim(article, silent=delivery.silent)
            self._state.acknowledge_verbatim_delivery(article.id)
            _LOGGER.info(
                "Verbatim article published: source=%s published_at=%s",
                article.source_id,
                article.published_at.isoformat(),
            )

    async def _publish_context_budget_alert(
        self, overflows: tuple[HistoricalContextOverflow, ...], now: pendulum.DateTime
    ) -> None:
        fingerprints = context_budget_fingerprints(overflows)
        try:
            if not (source_ids := self._state.context_budget_sources_requiring_alert(fingerprints)):
                return
            alerted = set(source_ids)
            details = [
                f"{label}: " + ", ".join(f"{o.source_id} ({o.role})" for o in matched)
                for reason, label in (
                    ("document_limit", f"document limit ({self._settings.llm_history_max_documents})"),
                    (
                        "character_limit",
                        f"character limit ({self._settings.llm_history_max_characters}) after deterministic compaction",
                    ),
                )
                if (matched := [o for o in overflows if o.source_id in alerted and o.reason == reason])
            ]
            await self._ops_delivery.publish_alert(
                "Weather history exceeds configured input limits",
                "Mandatory weather history was omitted by the configured " + "; ".join(details) + ".",
            )
            self._state.mark_context_budget_alerted({sid: fingerprints[sid] for sid in source_ids}, now)
        except Exception:
            _LOGGER.exception("Failed to publish or record context budget alert")
