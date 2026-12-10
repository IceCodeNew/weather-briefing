from __future__ import annotations

import asyncio
import inspect
import os
from typing import TYPE_CHECKING

import pendulum
import pytest

from weather_briefing import cli
from weather_briefing.config import Settings
from weather_briefing.persistence import SQLiteStateStore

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


def test_parser_version_cron_and_briefing_delivery_policy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = cli.build_parser()
    args = parser.parse_args(["run", "forecast", "--date", "2026-07-02"])
    assert args.command == "run"
    assert args.kind == "forecast"
    assert args.date == "2026-07-02"
    diag = parser.parse_args(["diagnostics", "rendered-text", "enable", "--for", "15m"])
    assert diag.duration_seconds == 900
    with pytest.raises(SystemExit):
        parser.parse_args(["diagnostics", "rendered-text", "enable", "--for", "25h"])
    with pytest.raises(SystemExit):
        parser.parse_args(["--version"])
    assert capsys.readouterr().out.strip()

    assert cli.hour_in_cron(9, "9-23") is True
    assert cli.hour_in_cron(8, "9-23") is False
    assert cli.hour_in_cron(25, "9-23") is False

    _prep_env(monkeypatch, tmp_path)
    settings = Settings.from_env()
    with SQLiteStateStore(settings.state_path) as store:
        assert cli._briefing_delivery_policy(
            "forecast", pendulum.datetime(2026, 7, 1, 8, 0, tz="Asia/Shanghai"), settings, store, run_now=False
        ) == (False, False)
        assert cli._briefing_delivery_policy(
            "briefing", pendulum.datetime(2026, 7, 1, 14, 0, tz="Asia/Shanghai"), settings, store, run_now=True
        ) == (True, False)
        assert cli._briefing_delivery_policy(
            "briefing", pendulum.datetime(2026, 7, 1, 23, 0, tz="Asia/Shanghai"), settings, store, run_now=False
        ) == (True, True)


async def test_cli_run_rejects_invalid_date_and_skips_outside_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _prep_env(monkeypatch, tmp_path)
    with pytest.raises(ValueError, match="only supported for run forecast"):
        await cli.run("briefing", enforce_window=False, forecast_date="2026-07-02")
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await cli.run("forecast", enforce_window=False, forecast_date="07/02/2026")
    with pytest.raises(ValueError, match="valid date"):
        await cli.run("forecast", enforce_window=False, forecast_date="2026-02-30")
    # Outside window exits cleanly without hitting network
    await cli.run("forecast", enforce_window=True, at="2026-07-01T15:00:00+08:00")
    # Service status skips cleanly when no providers configured
    await cli.run_service_status()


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


def test_main_dispatches_diagnostics_and_exits_nonzero_on_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _prep_env(monkeypatch, tmp_path)
    monkeypatch.setattr("sys.argv", ["weather-briefing", "diagnostics", "rendered-text", "status"])
    cli.main()
    assert "is disabled" in capsys.readouterr().out

    monkeypatch.setattr("sys.argv", ["weather-briefing", "run", "briefing", "--date", "2026-07-02"])
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 1
