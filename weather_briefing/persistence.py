from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import re
import sqlite3
import sys
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, NoReturn, Self, TextIO, TypeGuard

import pendulum

from .models import Article, BriefingRecord, ServiceSurface, SourceDocument, WeatherWarning
from .time_utils import require_aware_datetime

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator, Generator, Mapping
    from pathlib import Path

    from .models import RenderedTextDiagnostics, ServiceStatusMessage

_LOGGER = logging.getLogger("weather_briefing.state")
_ROOT_LOGGER = logging.getLogger("weather_briefing")
_STORAGE_TIME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$")
_TIME_FORMAT = "YYYY-MM-DD[T]HH:mm:ss.SSSSSS[Z]"
_DIAG_KEY = "rendered_text"
_DIAGNOSTIC_BUSY_TIMEOUT = 0.1
SENSITIVE_SDK_LOGGERS = ("any_llm", "openai", "httpx", "httpcore")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS articles (id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, published_at TEXT NOT NULL, content TEXT NOT NULL,
    is_verbatim INTEGER NOT NULL, processed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS pending_articles (id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, published_at TEXT NOT NULL, content TEXT NOT NULL,
    is_verbatim INTEGER NOT NULL, first_seen_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS briefings (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    body TEXT NOT NULL, published_at TEXT NOT NULL, notification_payload TEXT);
CREATE TABLE IF NOT EXISTS verbatim_delivery_queue (sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id TEXT NOT NULL UNIQUE REFERENCES articles(id),
    silent INTEGER NOT NULL CHECK (silent IN (0, 1)), queued_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS warnings (id TEXT PRIMARY KEY, payload TEXT NOT NULL, last_confirmed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS context_snapshots (id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL,
    name TEXT NOT NULL, url TEXT NOT NULL, content TEXT NOT NULL, language TEXT NOT NULL DEFAULT 'zh-CN',
    history_summary TEXT, history_value TEXT, observed_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS context_budget_alert (source_id TEXT PRIMARY KEY,
    content_fingerprint TEXT NOT NULL, alerted_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS service_status_message_state (source_id TEXT NOT NULL, incident_id TEXT NOT NULL,
    observed_revision_id TEXT NOT NULL, observed_title TEXT NOT NULL, observed_status TEXT NOT NULL,
    observed_body TEXT NOT NULL, observed_at TEXT NOT NULL, decided_revision_id TEXT,
    should_notify INTEGER CHECK (should_notify IN (0, 1)), handled_revision_id TEXT, handled_title TEXT,
    handled_status TEXT, handled_body TEXT, handled_surfaces TEXT, handled_at TEXT,
    PRIMARY KEY(source_id, incident_id));
CREATE TABLE IF NOT EXISTS service_status_message_delivery (source_id TEXT NOT NULL, incident_id TEXT NOT NULL,
    revision_id TEXT NOT NULL, publisher_id TEXT NOT NULL, delivered_at TEXT NOT NULL,
    PRIMARY KEY(source_id, incident_id, revision_id, publisher_id));
CREATE TABLE IF NOT EXISTS source_health (source_id TEXT PRIMARY KEY, first_checked_at TEXT NOT NULL,
    last_article_at TEXT, stale_alerted_at TEXT);
CREATE TABLE IF NOT EXISTS task_health (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    consecutive_failures INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS task_failure_alert (singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
    alerted_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rss_failure_tracker (source_id TEXT PRIMARY KEY,
    consecutive_failures INTEGER NOT NULL DEFAULT 0, failure_alerted_at TEXT);
INSERT OR IGNORE INTO task_health(singleton, consecutive_failures) VALUES (1, 0);
"""
_MIGRATIONS = (
    ("context_snapshots", "history_summary", "TEXT"),
    ("context_snapshots", "history_value", "TEXT"),
    ("context_snapshots", "language", "TEXT NOT NULL DEFAULT 'zh-CN'"),
    ("briefings", "notification_payload", "TEXT"),
    ("service_status_message_state", "handled_surfaces", "TEXT"),
)


class StateDirectoryInUseError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class VerbatimDelivery:
    article: Article
    silent: bool


@dataclass(frozen=True, slots=True)
class ServiceStatusMessageState:
    observed_revision_id: str
    decided_revision_id: str | None
    should_notify: bool | None
    handled_revision_id: str | None
    handled_title: str | None
    handled_status: str | None
    handled_body: str | None
    handled_surfaces: tuple[ServiceSurface, ...] | None


def _fail(msg: str, cause: Exception | None = None) -> NoReturn:
    if cause is not None:
        raise ValueError(msg) from cause
    raise ValueError(msg)


def _in(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _ts(value: pendulum.DateTime, context: str = "State timestamp") -> str:
    return require_aware_datetime(value, context=context).in_timezone("UTC").format(_TIME_FORMAT)


def _cutoff(now: pendulum.DateTime, hours: int, context: str) -> str:
    return _ts(require_aware_datetime(now, context=context).subtract(hours=hours))


def _parse_time(value: str) -> pendulum.DateTime:
    if not _STORAGE_TIME_RE.fullmatch(value):
        _fail("State timestamp must use fixed-width UTC format")
    return pendulum.from_format(value, _TIME_FORMAT, tz="UTC")


def _opt_str(value: object) -> str | None:
    return None if value is None else str(value)


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(k, str) for k in value)


def _is_str_list(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(isinstance(s, str) for s in value)


def _decode_json_str(value: object, label: str) -> object:
    if not isinstance(value, str):
        _fail(f"{label} must be JSON text")
    return json.loads(value)


def _article_from_row(r: sqlite3.Row) -> Article:
    return Article(
        str(r["id"]),
        str(r["source_id"]),
        str(r["source_name"]),
        str(r["title"]),
        str(r["url"]),
        _parse_time(r["published_at"]),
        str(r["content"]),
        bool(r["is_verbatim"]),
    )


def _stored_notification_payload(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    decoded = _decode_json_str(value, "Stored notification payload")
    if not _is_str_dict(decoded):
        _fail("Stored notification payload must be an object with string keys")
    return decoded


def _stored_warning(row: sqlite3.Row) -> WeatherWarning:
    decoded = _decode_json_str(row["payload"], "Stored warning payload")
    if not _is_str_dict(decoded):
        _fail("Stored warning payload must be an object with string keys")
    if not _is_str_list(source_ids := decoded.get("source_ids")):
        _fail("Stored warning payload source_ids must be a list of strings")
    fields: dict[str, str] = {}
    for key in ("id", "title", "status", "detail"):
        if not isinstance(val := decoded.get(key), str):
            _fail(f"Stored warning payload {key} must be a string")
        fields[key] = val
    if fields["id"] != row["id"]:
        _fail("Stored warning payload id must match its row id")
    return WeatherWarning(
        fields["id"],
        fields["title"],
        fields["status"],
        fields["detail"],
        tuple(source_ids),
        _parse_time(row["last_confirmed_at"]),
    )


def _stored_surfaces(value: object) -> tuple[ServiceSurface, ...] | None:
    if value is None:
        return None
    decoded = _decode_json_str(value, "Stored service-status surfaces")
    if not _is_str_list(decoded):
        _fail("Stored service-status surfaces must be a list of strings")
    try:
        return tuple(ServiceSurface(s) for s in decoded)
    except ValueError as exc:
        _fail("Stored service-status surface is unsupported", exc)


def initialize_state(connection: sqlite3.Connection) -> None:
    connection.executescript(_SCHEMA_SQL)
    cols_cache: dict[str, set[str]] = {}
    for table, column, col_def in _MIGRATIONS:
        cols = cols_cache.setdefault(table, {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")})
        if column not in cols:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
    connection.commit()


class SQLiteStateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        initialize_state(self._conn)

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _exec(self, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Cursor:
        cur = self._conn.execute(sql, params)
        self._conn.commit()
        return cur

    def _commit_checked(self, cursor: sqlite3.Cursor, message: str) -> None:
        if cursor.rowcount != 1:
            self._conn.rollback()
            raise RuntimeError(message)
        self._conn.commit()

    def _insert_articles(self, table: str, ts_col: str, articles: tuple[Article, ...], ts_str: str) -> None:
        self._conn.executemany(
            f"INSERT OR IGNORE INTO {table} "  # noqa: S608
            f"(id, source_id, source_name, title, url, published_at, content, is_verbatim, {ts_col}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    a.id,
                    a.source_id,
                    a.source_name,
                    a.title,
                    a.url,
                    _ts(a.published_at),
                    a.content,
                    a.is_verbatim,
                    ts_str,
                )
                for a in articles
            ],
        )

    def commit_result(  # noqa: PLR0913
        self,
        *,
        kind: str,
        body: str | None,
        articles: tuple[Article, ...],
        context_documents: tuple[SourceDocument, ...],
        active_warnings: tuple[WeatherWarning, ...],
        resolved_warning_ids: tuple[str, ...],
        recorded_at: pendulum.DateTime,
        verbatim_silent: bool,
        notification_payload: Mapping[str, object] | None = None,
    ) -> None:
        recorded_at = require_aware_datetime(recorded_at, context="Result recording time")
        confirmed = {a.id for a in articles} | {d.id for d in context_documents}
        ts_str = _ts(recorded_at)
        with self._conn:
            if body is None:
                self._insert_articles("pending_articles", "first_seen_at", articles, ts_str)
            else:
                self._insert_articles("articles", "processed_at", articles, ts_str)
                if articles:
                    self._conn.execute(
                        f"DELETE FROM pending_articles WHERE id IN ({_in(len(articles))})",  # noqa: S608
                        tuple(a.id for a in articles),
                    )
            self._conn.executemany(
                "INSERT INTO context_snapshots(source_id, name, url, content, language, "
                "history_summary, history_value, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (d.id, d.name, d.url, d.content, d.language, d.history_summary, d.history_value, ts_str)
                    for d in context_documents
                ],
            )
            if body is not None:
                encoded = (
                    json.dumps(dict(notification_payload), ensure_ascii=False, separators=(",", ":"))
                    if notification_payload is not None
                    else None
                )
                self._conn.execute(
                    "INSERT INTO briefings(kind, body, published_at, notification_payload) VALUES (?, ?, ?, ?)",
                    (kind, body, ts_str, encoded),
                )
                self._conn.executemany(
                    "INSERT OR IGNORE INTO verbatim_delivery_queue(article_id, silent, queued_at) VALUES (?, ?, ?)",
                    [(a.id, verbatim_silent, ts_str) for a in articles if a.is_verbatim],
                )
            if resolved_warning_ids:
                self._conn.execute(
                    f"DELETE FROM warnings WHERE id IN ({_in(len(resolved_warning_ids))})",  # noqa: S608
                    resolved_warning_ids,
                )
            for w in active_warnings:
                existing = self._conn.execute("SELECT last_confirmed_at FROM warnings WHERE id = ?", (w.id,)).fetchone()
                confirmed_at = (
                    recorded_at
                    if existing is None or bool(set(w.source_ids) & confirmed)
                    else _parse_time(existing["last_confirmed_at"])
                )
                payload = json.dumps(
                    {"id": w.id, "title": w.title, "status": w.status, "detail": w.detail, "source_ids": w.source_ids},
                    ensure_ascii=False,
                )
                self._conn.execute(
                    "INSERT INTO warnings(id, payload, last_confirmed_at) VALUES (?, ?, ?) "
                    "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload, "
                    "last_confirmed_at = excluded.last_confirmed_at",
                    (w.id, payload, _ts(confirmed_at)),
                )

    def record_success(self, now: pendulum.DateTime, *, history_hours: int, warning_retention_hours: int) -> None:
        hist = _cutoff(now, history_hours, "State pruning time")
        warn = _cutoff(now, warning_retention_hours, "State pruning time")
        with self._conn:
            self._conn.execute(
                "DELETE FROM articles WHERE processed_at < ? "
                "AND id NOT IN (SELECT article_id FROM verbatim_delivery_queue)",
                (hist,),
            )
            self._conn.execute("DELETE FROM briefings WHERE published_at < ?", (hist,))
            self._conn.execute("DELETE FROM context_snapshots WHERE observed_at < ?", (hist,))
            self._conn.execute("DELETE FROM warnings WHERE last_confirmed_at < ?", (warn,))
            self._conn.execute("UPDATE task_health SET consecutive_failures = 0 WHERE singleton = 1")
            self._conn.execute("DELETE FROM task_failure_alert WHERE singleton = 1")

    def known_article_ids(self, ids: tuple[str, ...]) -> set[str]:
        if not ids:
            return set()
        return {str(r["id"]) for r in self._conn.execute(f"SELECT id FROM articles WHERE id IN ({_in(len(ids))})", ids)}  # noqa: S608

    def pending_articles(self) -> tuple[Article, ...]:
        return tuple(
            _article_from_row(r)
            for r in self._conn.execute("SELECT * FROM pending_articles ORDER BY first_seen_at, published_at")
        )

    def recent_articles(self, now: pendulum.DateTime, history_hours: int) -> tuple[Article, ...]:
        rows = self._conn.execute(
            "SELECT * FROM articles WHERE published_at >= ? ORDER BY published_at",
            (_cutoff(now, history_hours, "Article history time"),),
        )
        return tuple(_article_from_row(r) for r in rows)

    def recent_briefings(self, now: pendulum.DateTime, history_hours: int) -> tuple[BriefingRecord, ...]:
        rows = self._conn.execute(
            "SELECT kind, body, published_at, notification_payload FROM briefings "
            "WHERE published_at >= ? ORDER BY published_at",
            (_cutoff(now, history_hours, "Briefing history time"),),
        )
        return tuple(
            BriefingRecord(
                str(r["kind"]),
                str(r["body"]),
                _parse_time(str(r["published_at"])),
                _stored_notification_payload(r["notification_payload"]),
            )
            for r in rows
        )

    def has_briefing_between(self, kind: str, start: pendulum.DateTime, end: pendulum.DateTime) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM briefings WHERE kind = ? AND published_at >= ? AND published_at <= ? LIMIT 1",
                (kind, _ts(start), _ts(end)),
            ).fetchone()
            is not None
        )

    def pending_verbatim_deliveries(self) -> tuple[VerbatimDelivery, ...]:
        rows = self._conn.execute(
            "SELECT articles.*, verbatim_delivery_queue.silent FROM verbatim_delivery_queue "
            "JOIN articles ON articles.id = verbatim_delivery_queue.article_id "
            "ORDER BY verbatim_delivery_queue.sequence"
        )
        return tuple(VerbatimDelivery(_article_from_row(r), bool(r["silent"])) for r in rows)

    def acknowledge_verbatim_delivery(self, article_id: str) -> None:
        self._exec("DELETE FROM verbatim_delivery_queue WHERE article_id = ?", (article_id,))

    def recent_context_documents(self, now: pendulum.DateTime, history_hours: int) -> tuple[SourceDocument, ...]:
        rows = self._conn.execute(
            "SELECT source_id, name, url, content, language, history_summary, history_value "
            "FROM context_snapshots WHERE observed_at >= ? ORDER BY observed_at",
            (_cutoff(now, history_hours, "Context history time"),),
        )
        return tuple(
            SourceDocument(
                str(r["source_id"]),
                str(r["name"]),
                str(r["url"]),
                str(r["content"]),
                str(r["language"]),
                history_summary=_opt_str(r["history_summary"]),
                history_value=_opt_str(r["history_value"]),
            )
            for r in rows
        )

    def context_budget_sources_requiring_alert(self, fingerprints: dict[str, str]) -> tuple[str, ...]:
        with self._conn:
            if not fingerprints:
                self._conn.execute("DELETE FROM context_budget_alert")
                return ()
            clause, keys = _in(len(fingerprints)), tuple(fingerprints)
            self._conn.execute(f"DELETE FROM context_budget_alert WHERE source_id NOT IN ({clause})", keys)  # noqa: S608
            rows = self._conn.execute(
                f"SELECT source_id, content_fingerprint FROM context_budget_alert WHERE source_id IN ({clause})",  # noqa: S608
                keys,
            )
            alerted = {str(r["source_id"]): str(r["content_fingerprint"]) for r in rows}
        return tuple(sid for sid, fp in fingerprints.items() if alerted.get(sid) != fp)

    def mark_context_budget_alerted(self, fingerprints: dict[str, str], alerted_at: pendulum.DateTime) -> None:
        ts_str = _ts(alerted_at, "Context budget alert time")
        with self._conn:
            self._conn.executemany(
                "INSERT INTO context_budget_alert(source_id, content_fingerprint, alerted_at) VALUES (?, ?, ?) "
                "ON CONFLICT(source_id) DO UPDATE SET content_fingerprint = excluded.content_fingerprint, "
                "alerted_at = excluded.alerted_at",
                [(sid, fp, ts_str) for sid, fp in fingerprints.items()],
            )

    def active_warnings(self, now: pendulum.DateTime, retention_hours: int) -> tuple[WeatherWarning, ...]:
        rows = self._conn.execute(
            "SELECT id, payload, last_confirmed_at FROM warnings WHERE last_confirmed_at >= ?",
            (_cutoff(now, retention_hours, "Warning retention time"),),
        )
        return tuple(_stored_warning(r) for r in rows)

    def record_source_check(
        self, source_id: str, checked_at: pendulum.DateTime, latest_at: pendulum.DateTime | None
    ) -> None:
        self._exec(
            """INSERT INTO source_health(source_id, first_checked_at, last_article_at, stale_alerted_at)
            VALUES (?, ?, ?, NULL) ON CONFLICT(source_id) DO UPDATE SET
                stale_alerted_at = CASE WHEN excluded.last_article_at IS NOT NULL
                    AND (source_health.last_article_at IS NULL
                        OR excluded.last_article_at > source_health.last_article_at)
                    THEN NULL ELSE source_health.stale_alerted_at END,
                last_article_at = CASE WHEN source_health.last_article_at IS NULL
                    OR excluded.last_article_at > source_health.last_article_at
                    THEN excluded.last_article_at ELSE source_health.last_article_at END""",
            (source_id, _ts(checked_at), _ts(latest_at) if latest_at else None),
        )

    def stale_sources_requiring_alert(
        self, source_ids: tuple[str, ...], now: pendulum.DateTime, stale_hours: int
    ) -> list[str]:
        if not source_ids:
            return []
        cutoff = require_aware_datetime(now, context="Stale source check time").subtract(hours=stale_hours)
        rows = self._conn.execute(
            "SELECT source_id, first_checked_at, last_article_at, stale_alerted_at "  # noqa: S608
            f"FROM source_health WHERE source_id IN ({_in(len(source_ids))})",
            source_ids,
        )
        by_id = {str(r["source_id"]): r for r in rows}
        return [
            sid
            for sid in source_ids
            if (r := by_id.get(sid)) is not None
            and r["stale_alerted_at"] is None
            and _parse_time(r["last_article_at"] or r["first_checked_at"]) < cutoff
        ]

    def _mark_sources_alerted(
        self, table: str, column: str, source_ids: tuple[str, ...], alerted_at: pendulum.DateTime
    ) -> None:
        ts_str = _ts(alerted_at)
        if source_ids:
            self._exec(
                f"UPDATE {table} SET {column} = ? WHERE source_id IN ({_in(len(source_ids))})",  # noqa: S608
                (ts_str, *source_ids),
            )

    def mark_stale_sources_alerted(self, source_ids: tuple[str, ...], alerted_at: pendulum.DateTime) -> None:
        self._mark_sources_alerted("source_health", "stale_alerted_at", source_ids, alerted_at)

    def record_failure(self) -> int:
        row = self._conn.execute(
            "UPDATE task_health SET consecutive_failures = consecutive_failures + 1 "
            "WHERE singleton = 1 RETURNING consecutive_failures"
        ).fetchone()
        self._conn.commit()
        return int(row["consecutive_failures"])

    def task_failure_requires_alert(self) -> bool:
        return self._conn.execute("SELECT 1 FROM task_failure_alert WHERE singleton = 1").fetchone() is None

    def mark_task_failure_alerted(self, alerted_at: pendulum.DateTime) -> None:
        self._exec("INSERT OR REPLACE INTO task_failure_alert(singleton, alerted_at) VALUES (1, ?)", (_ts(alerted_at),))

    def record_rss_fetch_failure(self, source_id: str) -> int:
        row = self._conn.execute(
            "INSERT INTO rss_failure_tracker(source_id, consecutive_failures, failure_alerted_at) VALUES (?, 1, NULL) "
            "ON CONFLICT(source_id) DO UPDATE SET consecutive_failures = consecutive_failures + 1 "
            "RETURNING consecutive_failures",
            (source_id,),
        ).fetchone()
        self._conn.commit()
        return int(row["consecutive_failures"])

    def record_rss_fetch_success(self, source_id: str) -> None:
        self._exec("DELETE FROM rss_failure_tracker WHERE source_id = ?", (source_id,))

    def rss_sources_requiring_failure_alert(self, source_ids: tuple[str, ...], threshold: int) -> list[str]:
        if not source_ids:
            return []
        rows = self._conn.execute(
            f"SELECT source_id FROM rss_failure_tracker WHERE source_id IN ({_in(len(source_ids))}) "  # noqa: S608
            "AND consecutive_failures >= ? AND failure_alerted_at IS NULL ORDER BY source_id",
            (*source_ids, threshold),
        )
        return [str(r["source_id"]) for r in rows]

    def mark_rss_failure_alerted(self, source_ids: tuple[str, ...], alerted_at: pendulum.DateTime) -> None:
        self._mark_sources_alerted("rss_failure_tracker", "failure_alerted_at", source_ids, alerted_at)

    # Service-status methods own transactions and must not run inside commit_result().
    def service_status_message_state(self, source_id: str, incident_id: str) -> ServiceStatusMessageState | None:
        r = self._conn.execute(
            "SELECT observed_revision_id, decided_revision_id, should_notify, handled_revision_id, "
            "handled_title, handled_status, handled_body, handled_surfaces "
            "FROM service_status_message_state WHERE source_id = ? AND incident_id = ?",
            (source_id, incident_id),
        ).fetchone()
        if r is None:
            return None
        return ServiceStatusMessageState(
            str(r["observed_revision_id"]),
            _opt_str(r["decided_revision_id"]),
            None if r["should_notify"] is None else bool(r["should_notify"]),
            _opt_str(r["handled_revision_id"]),
            _opt_str(r["handled_title"]),
            _opt_str(r["handled_status"]),
            _opt_str(r["handled_body"]),
            _stored_surfaces(r["handled_surfaces"]),
        )

    def observe_service_status_message(self, source_id: str, message: ServiceStatusMessage) -> None:
        self._exec(
            "INSERT INTO service_status_message_state(source_id, incident_id, observed_revision_id, observed_title, "
            "observed_status, observed_body, observed_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(source_id, incident_id) DO UPDATE SET observed_revision_id = excluded.observed_revision_id, "
            "observed_title = excluded.observed_title, observed_status = excluded.observed_status, "
            "observed_body = excluded.observed_body, observed_at = excluded.observed_at",
            (
                source_id,
                message.incident_id,
                message.revision_id,
                message.title,
                message.status,
                message.body,
                _ts(message.published_at),
            ),
        )

    def mark_service_status_message_decided(
        self, source_id: str, incident_id: str, revision_id: str, *, should_notify: bool
    ) -> None:
        cur = self._conn.execute(
            "UPDATE service_status_message_state SET decided_revision_id = ?, should_notify = ? "
            "WHERE source_id = ? AND incident_id = ? AND observed_revision_id = ?",
            (revision_id, int(should_notify), source_id, incident_id, revision_id),
        )
        self._commit_checked(cur, "Service-status message changed before its decision was recorded")

    def service_status_delivered_publishers(self, source_id: str, incident_id: str, revision_id: str) -> frozenset[str]:
        rows = self._conn.execute(
            "SELECT publisher_id FROM service_status_message_delivery "
            "WHERE source_id = ? AND incident_id = ? AND revision_id = ?",
            (source_id, incident_id, revision_id),
        )
        return frozenset(str(r["publisher_id"]) for r in rows)

    def mark_service_status_message_delivered(
        self, source_id: str, incident_id: str, revision_id: str, publisher_id: str, delivered_at: pendulum.DateTime
    ) -> None:
        self._exec(
            "INSERT OR IGNORE INTO service_status_message_delivery"
            "(source_id, incident_id, revision_id, publisher_id, delivered_at) VALUES (?, ?, ?, ?, ?)",
            (source_id, incident_id, revision_id, publisher_id, _ts(delivered_at)),
        )

    def mark_service_status_message_handled(
        self, source_id: str, message: ServiceStatusMessage, handled_at: pendulum.DateTime
    ) -> None:
        cur = self._conn.execute(
            "UPDATE service_status_message_state SET handled_revision_id = ?, handled_title = ?, handled_status = ?, "
            "handled_body = ?, handled_surfaces = ?, handled_at = ? "
            "WHERE source_id = ? AND incident_id = ? AND observed_revision_id = ?",
            (
                message.revision_id,
                message.title,
                message.status,
                message.body,
                json.dumps([s.value for s in message.surfaces], ensure_ascii=False, separators=(",", ":")),
                _ts(handled_at),
                source_id,
                message.incident_id,
                message.revision_id,
            ),
        )
        self._commit_checked(cur, "Service-status message changed before handling was recorded")


class SQLiteRuntimeDiagnostics:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(path, timeout=_DIAGNOSTIC_BUSY_TIMEOUT)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS runtime_diagnostics (name TEXT PRIMARY KEY, expires_at TEXT NOT NULL)"
        )
        self._conn.commit()

    def close(self) -> None:
        self._conn.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def enable_rendered_text_logging(self, expires_at: pendulum.DateTime) -> None:
        expires_at = require_aware_datetime(expires_at, context="Rendered text diagnostic expiration")
        self._conn.execute(
            "INSERT INTO runtime_diagnostics(name, expires_at) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET expires_at = excluded.expires_at",
            (_DIAG_KEY, _ts(expires_at)),
        )
        self._conn.commit()
        _LOGGER.warning("Sensitive rendered text diagnostic logging enabled until %s", expires_at.to_iso8601_string())

    def disable_rendered_text_logging(self) -> None:
        self._conn.execute("DELETE FROM runtime_diagnostics WHERE name = ?", (_DIAG_KEY,))
        self._conn.commit()
        _LOGGER.warning("Sensitive rendered text diagnostic logging disabled")

    def rendered_text_logging_until(self, now: pendulum.DateTime | None = None) -> pendulum.DateTime | None:
        current = require_aware_datetime(now or pendulum.now("UTC"), context="Rendered text diagnostic check time")
        row = self._conn.execute("SELECT expires_at FROM runtime_diagnostics WHERE name = ?", (_DIAG_KEY,)).fetchone()
        if row is None:
            return None
        expires_at = _parse_time(str(row["expires_at"]))
        if expires_at > current:
            return expires_at
        self._conn.execute("DELETE FROM runtime_diagnostics WHERE name = ?", (_DIAG_KEY,))
        self._conn.commit()
        _LOGGER.warning("Sensitive rendered text diagnostic logging expired at %s", expires_at.to_iso8601_string())
        return None

    def rendered_text_logging_enabled(self) -> bool:
        return self.rendered_text_logging_until() is not None


class _UTCISOFormatter(logging.Formatter):
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        del datefmt
        return pendulum.from_timestamp(record.created, tz="UTC").to_iso8601_string()


def configure_logging(*, debug: bool) -> None:
    formatter = _UTCISOFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    for logger, level in ((_ROOT_LOGGER, logging.DEBUG if debug else logging.INFO), (logging.root, logging.WARNING)):
        if not logger.handlers:
            handler = logging.StreamHandler(sys.stderr)
            handler.setFormatter(formatter)
            logger.addHandler(handler)
        logger.setLevel(level)
    _ROOT_LOGGER.propagate = False
    for handler in logging.root.handlers:
        handler.setLevel(logging.WARNING)
    for name in SENSITIVE_SDK_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def runtime_diagnostics(path: Path) -> Generator[RenderedTextDiagnostics | None]:
    try:
        diagnostics = SQLiteRuntimeDiagnostics(path)
    except (OSError, sqlite3.Error):
        _ROOT_LOGGER.warning(
            "Runtime diagnostics unavailable; continuing without sensitive rendered text logging", exc_info=True
        )
        yield None
        return
    with diagnostics:
        yield diagnostics


def manage_rendered_text_diagnostics(path: Path, action: object, duration_seconds: object = None) -> None:
    if not isinstance(action, str) or action not in {"enable", "disable", "status"}:
        _fail(f"Unsupported rendered text diagnostics action: {action}")
    validated_duration: int | None = None
    if action == "enable":
        if duration_seconds is None:
            _fail("Rendered text diagnostics require a duration")
        if not isinstance(duration_seconds, int) or isinstance(duration_seconds, bool) or duration_seconds <= 0:
            _fail("Rendered text diagnostics duration must be a positive integer")
        validated_duration = duration_seconds
    elif duration_seconds is not None:
        _fail("Rendered text diagnostics duration is only valid for enable")
    with SQLiteRuntimeDiagnostics(path) as diagnostics:
        if validated_duration is not None:
            expires = pendulum.now("UTC").add(seconds=validated_duration)
            diagnostics.enable_rendered_text_logging(expires)
            print(  # noqa: T201
                f"Rendered text diagnostic logging enabled until {expires.to_iso8601_string()}; "
                "rendered bodies require DEBUG logging"
            )
        elif action == "disable":
            diagnostics.disable_rendered_text_logging()
            print("Rendered text diagnostic logging disabled")  # noqa: T201
        elif (expires := diagnostics.rendered_text_logging_until()) is None:
            print("Rendered text diagnostic logging is disabled")  # noqa: T201
        else:
            print(  # noqa: T201
                f"Rendered text diagnostic logging is enabled until {expires.to_iso8601_string()}; "
                "rendered bodies require DEBUG logging"
            )


def _open_lock_file(state_database_path: Path, purpose: str) -> TextIO:
    state_database_path.parent.mkdir(parents=True, exist_ok=True)
    return (state_database_path.parent / f".weather-briefing.{purpose}.lock").open("a+", encoding="utf-8")


@contextmanager
def daemon_state_owner(state_database_path: Path) -> Generator[None]:
    lock_file = _open_lock_file(state_database_path, "daemon")
    try:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            msg = "Another weather-briefing daemon is already using the configured state directory"
            raise StateDirectoryInUseError(msg) from None
        yield
    finally:
        lock_file.close()


def _acquire_run_lock(state_database_path: Path) -> TextIO:
    lock_file = _open_lock_file(state_database_path, "run")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
    except BaseException:
        lock_file.close()
        raise
    return lock_file


def _close_cancelled_lock_acquisition(acquisition: asyncio.Future[TextIO]) -> None:
    try:
        acquisition.result().close()
    except (Exception, asyncio.CancelledError):  # noqa: BLE001
        return


@asynccontextmanager
async def serialized_state_run(state_database_path: Path) -> AsyncGenerator[None]:
    acquisition = asyncio.create_task(asyncio.to_thread(_acquire_run_lock, state_database_path))
    try:
        lock_file = await asyncio.shield(acquisition)
    except asyncio.CancelledError:
        acquisition.add_done_callback(_close_cancelled_lock_acquisition)
        raise
    try:
        yield
    finally:
        lock_file.close()
