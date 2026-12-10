from __future__ import annotations

import argparse
import asyncio
import logging
import re
import subprocess
from contextlib import AsyncExitStack
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pendulum
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from dotenv import load_dotenv

from . import __version__
from .api_client import LoggedAsyncClient
from .config import ConfigurationError, Settings, backfill_location_fields, state_path_from_env
from .delivery import DeliveryProvider, bark_delivery, stdout_delivery, telegram_delivery
from .geocoding import create_location_resolver
from .llm import FallbackLLMProvider, LazyServiceStatusLLM, LLMProvider, create_any_llm_provider
from .models import PublisherName, RenderedTextDiagnostics
from .persistence import (
    SQLiteStateStore,
    configure_logging,
    daemon_state_owner,
    manage_rendered_text_diagnostics,
    runtime_diagnostics,
    serialized_state_run,
)
from .service import BriefingService
from .service_status import ServiceStatusMonitor, service_status_providers
from .sources import RSSSource
from .time_utils import parse_aware_datetime
from .weather import weather_context_provider

if TYPE_CHECKING:
    from collections.abc import Sequence

    import httpx

    from .models import ResolvedLocation

_LOGGER = logging.getLogger("weather_briefing")
_DIAGNOSTIC_DURATION_RE = re.compile(r"^(?P<value>[1-9][0-9]*)(?P<unit>[smh])$")


def _git(repo_root: Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603
        ("git", "-C", str(repo_root), *args),  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _display_version() -> str:
    if not __version__.endswith("-dev"):
        return __version__
    repo_root = Path(__file__).resolve().parents[1]
    try:
        meta = _git(repo_root, "rev-parse", "--show-toplevel", "--short=7", "HEAD").splitlines()
        if len(meta) != 2 or Path(meta[0]).resolve() != repo_root:  # noqa: PLR2004
            return __version__
        dirty = "-dirty" if _git(repo_root, "status", "--porcelain") else ""
    except (OSError, subprocess.CalledProcessError):
        return __version__
    return f"{__version__.removesuffix('-dev')}{dirty}-g{meta[1]}"


class _VersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: str | Sequence[object] | None,
        option_string: str | None = None,
    ) -> None:
        del namespace, values, option_string
        print(f"{parser.prog} {_display_version()}")  # noqa: T201
        parser.exit()


def _diagnostic_duration_seconds(value: str) -> int:
    if (match := _DIAGNOSTIC_DURATION_RE.fullmatch(value)) is None:
        msg = "duration must use a positive value followed by s, m, or h"
        raise argparse.ArgumentTypeError(msg)
    seconds = int(match.group("value")) * {"s": 1, "m": 60, "h": 3600}[match.group("unit")]
    if seconds > 86_400:  # noqa: PLR2004
        msg = "duration cannot exceed 24h"
        raise argparse.ArgumentTypeError(msg)
    return seconds


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Generate a stateful weather briefing")
    parser.add_argument("-V", "--version", action=_VersionAction, nargs=0)
    sub = parser.add_subparsers(dest="command", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("kind", choices=("forecast", "briefing"))
    timing = run_p.add_mutually_exclusive_group()
    timing.add_argument("--enforce-window", action="store_true")
    timing.add_argument("--run-now", action="store_true")
    run_time = run_p.add_mutually_exclusive_group()
    run_time.add_argument("--at")
    run_time.add_argument("--date")
    sub.add_parser("daemon")
    sub.add_parser("service-status")
    rt_actions = (
        sub.add_parser("diagnostics")
        .add_subparsers(dest="diagnostics_topic", required=True)
        .add_parser("rendered-text")
        .add_subparsers(dest="diagnostics_action", required=True)
    )
    rt_actions.add_parser("enable").add_argument(
        "--for", dest="duration_seconds", required=True, type=_diagnostic_duration_seconds, metavar="DURATION"
    )
    rt_actions.add_parser("status")
    rt_actions.add_parser("disable")
    return parser


def _build_delivery(
    settings: Settings,
    client: httpx.AsyncClient,
    diagnostics: RenderedTextDiagnostics | None,
    *,
    publisher: str | None = None,
) -> DeliveryProvider:
    selected = publisher or settings.publisher
    if selected == PublisherName.STDOUT:
        return stdout_delivery(diagnostics)
    if selected == PublisherName.TELEGRAM:
        if settings.telegram_bot_token and settings.telegram_chat_id:
            return telegram_delivery(client, settings.telegram_bot_token, settings.telegram_chat_id, diagnostics)
        msg = "Telegram publisher requires TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID"
        raise ValueError(msg)
    if selected == PublisherName.BARK:
        if settings.bark_device_key:
            return bark_delivery(
                client,
                settings.bark_device_key,
                settings.bark_encryption_key,
                settings.bark_encryption_iv,
                diagnostics,
                base_url=settings.bark_base_url,
                group=settings.bark_group,
            )
        msg = "Bark publisher requires BARK_DEVICE_KEY"
        raise ValueError(msg)
    msg = f"Unsupported publisher: {selected}"
    raise ValueError(msg)


async def _build_llm(settings: Settings, diagnostics: RenderedTextDiagnostics | None) -> LLMProvider:
    primary = create_any_llm_provider(
        settings.llm_provider,
        settings.llm_model,
        settings.llm_max_output_tokens,
        api_key=settings.api_key,
        api_base=settings.llm_base_url,
        extra_headers=settings.llm_extra_headers,
        diagnostics=diagnostics,
    )
    if settings.llm_fallback_provider is None or settings.llm_fallback_model is None:
        return primary
    try:
        fallback = create_any_llm_provider(
            settings.llm_fallback_provider,
            settings.llm_fallback_model,
            settings.llm_max_output_tokens,
            extra_headers=settings.llm_fallback_extra_headers,
            diagnostics=diagnostics,
        )
    except Exception:
        await primary.aclose()
        raise
    return FallbackLLMProvider(
        primary, fallback, primary_name=settings.llm_provider, fallback_name=settings.llm_fallback_provider
    )


def hour_in_cron(hour: int, cron_hour: str) -> bool:
    if not 0 <= hour <= 23:  # noqa: PLR2004
        return False
    dt = datetime(2000, 1, 1, hour, tzinfo=UTC)
    return CronTrigger(hour=cron_hour, timezone=UTC).get_next_fire_time(None, dt) == dt


def _briefing_delivery_policy(
    kind: str, now: pendulum.DateTime, settings: Settings, state: SQLiteStateStore, *, run_now: bool
) -> tuple[bool, bool]:
    if kind != "briefing":
        return False, False
    if run_now:
        return True, False
    if hour_in_cron(now.hour, settings.hourly_cron) and not any(
        hour_in_cron(h, settings.hourly_cron) for h in range(now.hour + 1, 24)
    ):
        local_now = now.in_timezone(settings.timezone)
        if not state.has_briefing_between("briefing", local_now.start_of("day"), local_now):
            return True, True
    return False, False


def _save_resolved_location_fields(settings: Settings, locations: tuple[ResolvedLocation, ...]) -> None:
    try:
        if backfill_location_fields(settings.locations_path, settings.locations, locations):
            _LOGGER.info("Saved missing resolved fields to the location configuration")
    except ConfigurationError as exc:
        _LOGGER.warning(
            "Could not save resolved location fields; continuing without updating %s: %s", settings.locations_path, exc
        )


def _parse_forecast_date(value: str) -> pendulum.Date:
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
        msg = "Forecast date must use YYYY-MM-DD"
        raise ValueError(msg)
    try:
        target = date.fromisoformat(value)
    except ValueError:
        msg = "Forecast date must be a valid date"
        raise ValueError(msg) from None
    return pendulum.date(target.year, target.month, target.day)


async def run(
    kind: str,
    *,
    enforce_window: bool,
    at: str | None = None,
    forecast_date: str | None = None,
    run_now: bool = False,
) -> None:
    async with serialized_state_run(state_path_from_env()):
        settings = await asyncio.to_thread(Settings.from_env)
        configure_logging(debug=settings.debug)
        if forecast_date is not None and kind != "forecast":
            msg = "--date is only supported for run forecast"
            raise ValueError(msg)
        now = (
            pendulum.now(settings.timezone)
            if at is None
            else parse_aware_datetime(at, context="Run time").in_timezone(settings.timezone)
        )
        target_date = _parse_forecast_date(forecast_date) if forecast_date is not None else None
        if target_date is not None and target_date < now.in_timezone(settings.timezone).date():
            msg = "--date cannot be earlier than the current local date; use --at for historical tests"
            raise ValueError(msg)
        in_window = (
            now.hour == settings.greeting_hour if kind == "forecast" else hour_in_cron(now.hour, settings.hourly_cron)
        )
        if enforce_window and not in_window:
            _LOGGER.info("Skipping delayed %s run outside configured local-time window", kind)
            return
        _LOGGER.info("Starting %s run at %s", kind, now.to_iso8601_string())
        async with AsyncExitStack() as stack:
            diagnostics = stack.enter_context(runtime_diagnostics(settings.state_path))
            client = await stack.enter_async_context(
                LoggedAsyncClient(timeout=settings.http_timeout_seconds, follow_redirects=True)
            )
            delivery = _build_delivery(settings, client, diagnostics)
            llm = await _build_llm(settings, diagnostics)
            stack.push_async_callback(llm.aclose)
            resolver = create_location_resolver(
                client, settings.geocoding_cache_path, api_key=settings.geocoding_api_key
            )
            _LOGGER.info("Resolving %d location(s)", len(settings.locations))
            resolutions = [await resolver.resolve(loc) for loc in settings.locations]
            locations = tuple(loc for loc, _ in resolutions)
            await asyncio.to_thread(_save_resolved_location_fields, settings, locations)
            for loc, from_cache in resolutions:
                if loc.precision_reduced and not from_cache:
                    matched = loc.matched_name or "no matched name provided"
                    await delivery.publish_alert(
                        "Location match requires confirmation",
                        f'The configured location "{loc.name}" could not be resolved exactly and was matched at '
                        f'reduced precision as "{matched}" '
                        f"(latitude {loc.latitude:.7f}, longitude {loc.longitude:.7f}). "
                        f"Confirm that this location is correct. Add the coordinates to {settings.locations_path} "
                        "to avoid future lookups and approximation.",
                    )
            for loc in locations:
                _LOGGER.info("Processing location %s", loc.id)
                _LOGGER.debug("Location %s display name: %s", loc.id, loc.name)
                state_path = (
                    settings.state_path
                    if len(locations) == 1
                    else settings.state_path.with_name(
                        f"{settings.state_path.stem}-{loc.id}{settings.state_path.suffix or '.sqlite3'}"
                    )
                )
                with SQLiteStateStore(state_path) as state:
                    force_pub, silent = _briefing_delivery_policy(kind, now, settings, state, run_now=run_now)
                    qw_creds = (
                        (
                            settings.qweather_project_id,
                            settings.qweather_credential_id,
                            settings.qweather_private_key,
                            settings.qweather_jwt_lifetime_seconds,
                            settings.qweather_base_url,
                        )
                        if settings.qweather_project_id
                        and settings.qweather_credential_id
                        and settings.qweather_private_key
                        and settings.qweather_base_url
                        else None
                    )
                    service = BriefingService(
                        settings=settings,
                        location=loc,
                        state=state,
                        rss_source=RSSSource(
                            client,
                            max_attempts=settings.rss_max_attempts,
                            retry_min_seconds=settings.rss_retry_min_seconds,
                            retry_max_seconds=settings.rss_retry_max_seconds,
                        ),
                        llm=llm,
                        delivery=delivery,
                        ops_delivery=delivery,
                        weather_context_provider=weather_context_provider(
                            client,
                            loc,
                            configured_providers=settings.weather_providers,
                            default_timezone=settings.timezone.name,
                            qweather_credentials=qw_creds,
                            nea_api_key=settings.nea_api_key,
                            open_meteo_api_key=settings.open_meteo_api_key,
                            aqicn_api_token=settings.aqicn_api_token,
                        ),
                    )
                    body = await service.run(
                        kind, now, forecast_date=target_date, force_publish=force_pub, silent=silent
                    )
                    if body is not None:
                        _LOGGER.info("Location %s %s published (%d characters)", loc.id, kind, len(body))
                    else:
                        _LOGGER.info("Location %s %s skipped (no content)", loc.id, kind)


async def run_service_status() -> None:
    async with serialized_state_run(state_path_from_env()):
        settings = await asyncio.to_thread(Settings.from_env)
        configure_logging(debug=settings.debug)
        if not settings.service_status_providers:
            _LOGGER.info("Skipping service-status run because no providers are configured")
            return
        async with AsyncExitStack() as stack:
            diagnostics = stack.enter_context(runtime_diagnostics(settings.state_path))
            client = await stack.enter_async_context(
                LoggedAsyncClient(timeout=settings.http_timeout_seconds, follow_redirects=True)
            )
            deliveries = tuple(
                (pub, _build_delivery(settings, client, diagnostics, publisher=pub))
                for pub in settings.service_status_publishers
            )
            status_llm = LazyServiceStatusLLM(lambda: _build_llm(settings, diagnostics))
            stack.push_async_callback(status_llm.aclose)
            with SQLiteStateStore(settings.state_path) as state:
                monitor = ServiceStatusMonitor(
                    service_status_providers(settings.service_status_providers, client),
                    state,
                    deliveries,
                    status_llm,
                    language=settings.service_status_language,
                )
                published = await monitor.run(pendulum.now(settings.timezone))
            _LOGGER.info("Service-status run published %d notification(s)", published)


async def daemon() -> None:
    state_path = state_path_from_env()
    with daemon_state_owner(state_path):
        async with serialized_state_run(state_path):
            settings = await asyncio.to_thread(Settings.from_env)
        configure_logging(debug=settings.debug)
        _LOGGER.info("Starting weather-briefing daemon (timezone: %s)", settings.timezone.name)
        scheduler = AsyncIOScheduler(timezone=settings.timezone)
        if settings.weather_briefings_enabled:
            scheduler.add_job(
                run,
                CronTrigger(hour=settings.greeting_hour, minute=settings.greeting_minute, timezone=settings.timezone),
                args=("forecast",),
                kwargs={"enforce_window": True},
                max_instances=1,
            )
            scheduler.add_job(
                run,
                CronTrigger(hour=settings.hourly_cron, minute=0, timezone=settings.timezone),
                args=("briefing",),
                kwargs={"enforce_window": True},
                max_instances=1,
            )
        if settings.service_status_providers:
            scheduler.add_job(
                run_service_status,
                CronTrigger.from_crontab(settings.service_status_cron, timezone=settings.timezone),
                max_instances=1,
            )
        scheduler.start()
        await asyncio.Event().wait()


def main() -> None:
    load_dotenv(override=False)
    args = build_parser().parse_args()
    configure_logging(debug=False)
    try:
        if args.command == "daemon":
            asyncio.run(daemon())
        elif args.command == "service-status":
            asyncio.run(run_service_status())
        elif args.command == "diagnostics":
            manage_rendered_text_diagnostics(
                state_path_from_env(), args.diagnostics_action, getattr(args, "duration_seconds", None)
            )
        else:
            asyncio.run(
                run(
                    args.kind,
                    enforce_window=args.enforce_window,
                    at=args.at,
                    forecast_date=args.date,
                    run_now=args.run_now,
                )
            )
    except Exception:
        _LOGGER.exception("weather-briefing terminated with an error")
        raise SystemExit(1) from None


if __name__ == "__main__":  # pragma: no cover - console-script bootstrap
    main()
