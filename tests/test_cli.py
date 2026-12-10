from __future__ import annotations

import asyncio
import inspect
import os
from typing import TYPE_CHECKING

import pytest

from weather_briefing import cli

if TYPE_CHECKING:
    from pathlib import Path


def _prep_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, **extra: str) -> None:
    for key in list(os.environ):
        if key.startswith(("BRIEFING_", "RSS_", "LLM_", "DEEPSEEK_", "PUBLISHER", "SERVICE_STATUS_", "WEATHER_")):
            monkeypatch.delenv(key, raising=False)
    locs = tmp_path / "locations.json"
    locs.write_text('[{"id": "home", "name": "Home", "latitude": 1.35, "longitude": 103.82}]', encoding="utf-8")
    env = {
        "BRIEFING_LOCATIONS_FILE": str(locs),
        "RSS_SOURCES_FILE": str(tmp_path / "rss.json"),
        "BRIEFING_STATE_PATH": str(tmp_path / "state.sqlite3"),
        "LLM_PROVIDER": "deepseek",
        "LLM_MODEL": "deepseek-chat",
        "PUBLISHER": "stdout",
        **extra,
    }
    for k, v in env.items():
        monkeypatch.setenv(k, v)


def test_parser_duration_limit_and_cron_window() -> None:
    parser = cli.build_parser()
    diag = parser.parse_args(["diagnostics", "rendered-text", "enable", "--for", "15m"])
    assert diag.duration_seconds == 900
    with pytest.raises(SystemExit):
        parser.parse_args(["diagnostics", "rendered-text", "enable", "--for", "25h"])

    assert cli.hour_in_cron(9, "9-23") is True
    assert cli.hour_in_cron(8, "9-23") is False
    assert cli.hour_in_cron(25, "9-23") is False


async def test_daemon_schedules_jobs_with_valid_run_signatures(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _prep_env(monkeypatch, tmp_path, SERVICE_STATUS_PROVIDERS="openai")
    scheduled: list[tuple[object, tuple[object, ...], dict[str, object]]] = []

    class _FakeScheduler:
        def __init__(self, *, timezone: object) -> None:
            self.timezone = timezone

        def add_job(
            self,
            func: object,
            trigger: object,
            *,
            args: tuple[object, ...] = (),
            kwargs: dict[str, object] | None = None,
            max_instances: int = 1,
        ) -> None:
            scheduled.append((func, args, kwargs or {}))

        def start(self) -> None:
            return None

    class _StopEvent:
        async def wait(self) -> None:
            raise asyncio.CancelledError

    monkeypatch.setattr(cli, "AsyncIOScheduler", _FakeScheduler)
    monkeypatch.setattr(cli.asyncio, "Event", _StopEvent)

    with pytest.raises(asyncio.CancelledError):
        await cli.daemon()

    assert len(scheduled) == 3
    run_sig = inspect.signature(cli.run)
    for func, args, kwargs in scheduled[:2]:
        assert func is cli.run
        bound = run_sig.bind(*args, **kwargs)
        assert bound.arguments["enforce_window"] is True
    assert scheduled[2][0] is cli.run_service_status
