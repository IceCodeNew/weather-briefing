from __future__ import annotations

import asyncio
import logging
import sqlite3
from typing import TYPE_CHECKING

import pendulum
import pytest

from weather_briefing.models import Article, ServiceStatusMessage, ServiceSurface, SourceDocument, WeatherWarning
from weather_briefing.persistence import (
    SQLiteRuntimeDiagnostics,
    SQLiteStateStore,
    StateDirectoryInUseError,
    configure_logging,
    daemon_state_owner,
    initialize_state,
    manage_rendered_text_diagnostics,
    runtime_diagnostics,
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


def test_commit_result_warnings_verbatim_queue_and_pruning(tmp_path: Path) -> None:
    db = tmp_path / "state.sqlite3"
    art_v = Article("a1", "rss", "Official", "Forecast", "https://example.com/1", _now(6), "Body", is_verbatim=True)
    art_p = Article("a2", "rss", "Official", "Note", "https://example.com/2", _now(7), "Pending", is_verbatim=False)
    doc = SourceDocument(
        "weather:open-meteo", "Open-Meteo", "https://open-meteo.com/", "Clear", history_summary="Clear"
    )
    warn = WeatherWarning("w1", "Storm", "Yellow", "Gusts", ("a1",), _now(8))

    with SQLiteStateStore(db) as store:
        # Silent skip stores pending articles without publishing
        store.commit_result(
            kind="briefing",
            body=None,
            articles=(art_p,),
            context_documents=(doc,),
            active_warnings=(warn,),
            resolved_warning_ids=(),
            recorded_at=_now(8),
            verbatim_silent=False,
        )
        assert [a.id for a in store.pending_articles()] == ["a2"]
        assert store.known_article_ids(("a1", "a2")) == set()

        # Publishing promotes pending articles, queues verbatim, and preserves warning timestamp when not re-cited
        store.commit_result(
            kind="forecast",
            body="Sunny",
            articles=(art_v, art_p),
            context_documents=(doc,),
            active_warnings=(WeatherWarning("w1", "Storm", "Yellow", "Updated", ("other",), _now(10)),),
            resolved_warning_ids=(),
            recorded_at=_now(10),
            verbatim_silent=True,
            notification_payload={"headline": "Sunny"},
        )
        assert store.pending_articles() == ()
        assert store.known_article_ids(("a1", "a2")) == {"a1", "a2"}
        assert store.has_briefing_between("forecast", _now(9), _now(11)) is True
        briefings = store.recent_briefings(_now(10), 24)
        assert briefings[0].notification_payload == {"headline": "Sunny"}
        active = store.active_warnings(_now(10), 12)
        assert active[0].last_confirmed_at == _now(8)

        # Pruning preserves articles still queued for verbatim delivery
        store.record_success(_now(10).add(hours=72), history_hours=48, warning_retention_hours=12)
        pending_v = store.pending_verbatim_deliveries()
        assert len(pending_v) == 1
        assert pending_v[0].article.id == "a1"
        assert pending_v[0].silent is True
        assert store.known_article_ids(("a1", "a2")) == {"a1"}
        store.acknowledge_verbatim_delivery("a1")
        assert store.pending_verbatim_deliveries() == ()


def test_rss_health_context_budget_and_task_failure_tracking(tmp_path: Path) -> None:
    db = tmp_path / "health.sqlite3"
    t0 = _now(8)
    with SQLiteStateStore(db) as store:
        store.record_rss_check("s1", t0, failed=True)
        store.record_rss_check("s1", t0.add(hours=1), failed=True)
        assert store.rss_sources_requiring_failure_alert(("s1",), threshold=2) == ["s1"]
        store.mark_rss_alerted("failure", ("s1",), t0.add(hours=1))
        assert store.rss_sources_requiring_failure_alert(("s1",), threshold=2) == []

        assert store.stale_sources_requiring_alert(("s1",), t0.add(hours=30), stale_hours=24) == ["s1"]
        store.mark_rss_alerted("stale", ("s1",), t0.add(hours=30))
        assert store.stale_sources_requiring_alert(("s1",), t0.add(hours=31), stale_hours=24) == []
        # Fresh article clears stale alert and failure tracker
        store.record_rss_check("s1", t0.add(hours=32), latest_at=t0.add(hours=32))
        assert store.stale_sources_requiring_alert(("s1",), t0.add(hours=33), stale_hours=24) == []

        assert store.record_failure() == 1
        assert store.task_failure_requires_alert() is True
        store.mark_task_failure_alerted(t0)
        assert store.task_failure_requires_alert() is False

        assert store.context_budget_sources_requiring_alert({"w": "fp1"}) == ("w",)
        store.mark_context_budget_alerted({"w": "fp1"}, t0)
        assert store.context_budget_sources_requiring_alert({"w": "fp1"}) == ()
        assert store.context_budget_sources_requiring_alert({"w": "fp2"}) == ("w",)
        assert store.context_budget_sources_requiring_alert({}) == ()


def test_service_status_persistence_lifecycle_and_stale_revision_guard(tmp_path: Path) -> None:
    db = tmp_path / "status.sqlite3"
    m1 = ServiceStatusMessage(
        "inc-1", "rev-1", "API down", "investigating", "Outage", "https://s/1", _now(8), (ServiceSurface.API,)
    )
    m2 = ServiceStatusMessage(
        "inc-1", "rev-2", "API up", "resolved", "Fixed", "https://s/1", _now(9), (ServiceSurface.API,)
    )
    with SQLiteStateStore(db) as store:
        assert store.service_status_message_state("src", "inc-1") is None
        store.observe_service_status_message("src", m1)
        store.mark_service_status_message_decided("src", "inc-1", "rev-1", should_notify=True)
        store.mark_service_status_message_delivered("src", "inc-1", "rev-1", "telegram", _now(8))
        assert store.service_status_delivered_publishers("src", "inc-1", "rev-1") == frozenset({"telegram"})
        store.mark_service_status_message_handled("src", m1, _now(8))
        st = store.service_status_message_state("src", "inc-1")
        assert st is not None
        assert st.handled_revision_id == "rev-1"
        assert st.handled_surfaces == (ServiceSurface.API,)

        # Race protection: observing rev-2 rejects stale rev-1 decision/handle commits
        store.observe_service_status_message("src", m2)
        with pytest.raises(RuntimeError, match="changed before its decision"):
            store.mark_service_status_message_decided("src", "inc-1", "rev-1", should_notify=False)
        with pytest.raises(RuntimeError, match="changed before handling"):
            store.mark_service_status_message_handled("src", m1, _now(9))

        # Corrupted stored warning JSON is rejected on read
        store._conn.execute(
            "INSERT INTO warnings(id, payload, last_confirmed_at) VALUES (?, ?, ?)",
            (
                "bad-w",
                '{"id": "other", "title": "t", "status": "s", "detail": "d", "source_ids": ["a"]}',
                "2026-07-01T08:00:00.000000Z",
            ),
        )
        store._conn.commit()
        with pytest.raises(ValueError, match="match its row id"):
            store.active_warnings(_now(8), 12)


def test_runtime_diagnostics_cli_management_and_logging_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "diag.sqlite3"
    manage_rendered_text_diagnostics(db, "status")
    assert "is disabled" in capsys.readouterr().out
    manage_rendered_text_diagnostics(db, "enable", 60)
    assert "enabled until" in capsys.readouterr().out
    with SQLiteRuntimeDiagnostics(db) as diag:
        assert diag.rendered_text_logging_enabled() is True
        # Expired diagnostic auto-clears
        assert diag.rendered_text_logging_until(pendulum.now("UTC").add(hours=2)) is None
    manage_rendered_text_diagnostics(db, "disable")
    assert "disabled" in capsys.readouterr().out

    for args, pattern in (
        (("bogus", None), "Unsupported"),
        (("enable", None), "require a duration"),
        (("enable", True), "positive integer"),
        (("status", 10), "only valid for enable"),
    ):
        with pytest.raises(ValueError, match=pattern):
            manage_rendered_text_diagnostics(db, *args)

    with runtime_diagnostics(db) as diag_ctx:
        assert diag_ctx is not None

    configure_logging(debug=True)
    assert logging.getLogger("weather_briefing").level == logging.DEBUG
    assert logging.getLogger("httpx").level == logging.WARNING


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
