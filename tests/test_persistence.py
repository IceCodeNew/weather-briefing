from __future__ import annotations

import asyncio
import sqlite3
from typing import TYPE_CHECKING

import pendulum
import pytest

from weather_briefing.models import ServiceStatusMessage, ServiceSurface
from weather_briefing.persistence import (
    SQLiteStateStore,
    StateDirectoryInUseError,
    daemon_state_owner,
    initialize_state,
    serialized_state_run,
)

if TYPE_CHECKING:
    from pathlib import Path


def _now(hour: int = 8) -> pendulum.DateTime:
    return pendulum.datetime(2026, 7, 1, hour, 0, tz="UTC")


def test_sqlite_migrations_upgrade_legacy_tables(tmp_path: Path) -> None:
    db = tmp_path / "legacy.sqlite3"
    conn = sqlite3.connect(db)
    conn.executescript("""
        CREATE TABLE briefings (
            id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, body TEXT NOT NULL, published_at TEXT NOT NULL
        );
        CREATE TABLE context_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL, name TEXT NOT NULL,
            url TEXT NOT NULL, content TEXT NOT NULL, observed_at TEXT NOT NULL
        );
        CREATE TABLE service_status_message_state (
            source_id TEXT NOT NULL, incident_id TEXT NOT NULL, observed_revision_id TEXT NOT NULL,
            observed_title TEXT NOT NULL, observed_status TEXT NOT NULL, observed_body TEXT NOT NULL,
            observed_at TEXT NOT NULL, PRIMARY KEY(source_id, incident_id)
        );
    """)
    initialize_state(conn)
    for table, col in (
        ("briefings", "notification_payload"),
        ("context_snapshots", "language"),
        ("context_snapshots", "history_summary"),
        ("context_snapshots", "history_value"),
        ("service_status_message_state", "handled_surfaces"),
    ):
        cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
        assert col in cols
    conn.close()


def test_service_status_stale_revision_guard(tmp_path: Path) -> None:
    db = tmp_path / "status.sqlite3"
    m1 = ServiceStatusMessage(
        "inc-1", "rev-1", "API down", "investigating", "Outage", "https://s/1", _now(8), (ServiceSurface.API,)
    )
    m2 = ServiceStatusMessage(
        "inc-1", "rev-2", "API up", "resolved", "Fixed", "https://s/1", _now(9), (ServiceSurface.API,)
    )
    with SQLiteStateStore(db) as store:
        store.observe_service_status_message("src", m1)
        store.observe_service_status_message("src", m2)
        with pytest.raises(RuntimeError, match="changed before its decision"):
            store.mark_service_status_message_decided("src", "inc-1", "rev-1", should_notify=False)
        with pytest.raises(RuntimeError, match="changed before handling"):
            store.mark_service_status_message_handled("src", m1, _now(9))


async def test_daemon_owner_and_serialized_state_run_locks(tmp_path: Path) -> None:
    db = tmp_path / "lock.sqlite3"
    with daemon_state_owner(db), pytest.raises(StateDirectoryInUseError), daemon_state_owner(db):
        pass

    events: list[str] = []

    async def hold() -> None:
        async with serialized_state_run(db):
            events.append("enter-1")
            await asyncio.sleep(0.05)
            events.append("exit-1")

    async def wait() -> None:
        await asyncio.sleep(0.01)
        async with serialized_state_run(db):
            events.append("enter-2")

    await asyncio.gather(hold(), wait())
    assert events == ["enter-1", "exit-1", "enter-2"]
