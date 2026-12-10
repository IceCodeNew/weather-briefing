from __future__ import annotations

import json
import logging
import re
import sqlite3
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, TypeGuard

import pendulum

from weather_briefing.models import Article, BriefingRecord, ServiceSurface, SourceDocument, WeatherWarning
from weather_briefing.time_utils import require_aware_datetime

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping
    from pathlib import Path

    from weather_briefing.models import RenderedTextDiagnostics, ServiceStatusMessage

_LOGGER = logging.getLogger("weather_briefing.state")
_ROOT_LOGGER = logging.getLogger("weather_briefing")
_STORAGE_TIME_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z$")
_TIME_FORMAT = "YYYY-MM-DD[T]HH:mm:ss.SSSSSS[Z]"
_RENDERED_TEXT_DIAGNOSTIC = "rendered_text"
_DIAGNOSTIC_BUSY_TIMEOUT = 0.1
SENSITIVE_SDK_LOGGERS = ("any_llm", "openai", "httpx", "httpcore")

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS articles (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, published_at TEXT NOT NULL,
    content TEXT NOT NULL, is_verbatim INTEGER NOT NULL, processed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending_articles (
    id TEXT PRIMARY KEY, source_id TEXT NOT NULL, source_name TEXT NOT NULL,
    title TEXT NOT NULL, url TEXT NOT NULL, published_at TEXT NOT NULL,
    content TEXT NOT NULL, is_verbatim INTEGER NOT NULL, first_seen_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS briefings (
    id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
    body TEXT NOT NULL, published_at TEXT NOT NULL, notification_payload TEXT
);
CREATE TABLE IF NOT EXISTS verbatim_delivery_queue (
    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id TEXT NOT NULL UNIQUE REFERENCES articles(id),
    silent INTEGER NOT NULL CHECK (silent IN (0, 1)), queued_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS warnings (
    id TEXT PRIMARY KEY, payload TEXT NOT NULL, last_confirmed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT, source_id TEXT NOT NULL,
    name TEXT NOT NULL, url TEXT NOT NULL, content TEXT NOT NULL,
    language TEXT NOT NULL DEFAULT 'zh-CN', history_summary TEXT, history_value TEXT,
    observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS context_budget_alert (
    source_id TEXT PRIMARY KEY, content_fingerprint TEXT NOT NULL, alerted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS service_status_message_state (
    source_id TEXT NOT NULL, incident_id TEXT NOT NULL,
    observed_revision_id TEXT NOT NULL, observed_title TEXT NOT NULL,
    observed_status TEXT NOT NULL, observed_body TEXT NOT NULL, observed_at TEXT NOT NULL,
    decided_revision_id TEXT, should_notify INTEGER CHECK (should_notify IN (0, 1)),
    handled_revision_id TEXT, handled_title TEXT, handled_status TEXT,
    handled_body TEXT, handled_surfaces TEXT, handled_at TEXT,
    PRIMARY KEY(source_id, incident_id)
);
CREATE TABLE IF NOT EXISTS service_status_message_delivery (
    source_id TEXT NOT NULL, incident_id TEXT NOT NULL,
    revision_id TEXT NOT NULL, publisher_id TEXT NOT NULL, delivered_at TEXT NOT NULL,
    PRIMARY KEY(source_id, incident_id, revision_id, publisher_id)
);
CREATE TABLE IF NOT EXISTS source_health (
    source_id TEXT PRIMARY KEY, first_checked_at TEXT NOT NULL,
    last_article_at TEXT, stale_alerted_at TEXT
);
CREATE TABLE IF NOT EXISTS task_health (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), consecutive_failures INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS task_failure_alert (
    singleton INTEGER PRIMARY KEY CHECK (singleton = 1), alerted_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS rss_failure_tracker (
    source_id TEXT PRIMARY KEY, consecutive_failures INTEGER NOT NULL DEFAULT 0, failure_alerted_at TEXT
);
INSERT OR IGNORE INTO task_health(singleton, consecutive_failures) VALUES (1, 0);
"""

_MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("context_snapshots", "history_summary", "TEXT"),
    ("context_snapshots", "history_value", "TEXT"),
    ("context_snapshots", "language", "TEXT NOT NULL DEFAULT 'zh-CN'"),
    ("briefings", "notification_payload", "TEXT"),
    ("service_status_message_state", "handled_surfaces", "TEXT"),
)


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


def _in_clause(count: int) -> str:
    return ",".join("?" for _ in range(count))


def _storage_time(value: pendulum.DateTime) -> str:
    return require_aware_datetime(value, context="State timestamp").in_timezone("UTC").format(_TIME_FORMAT)


def _parse_time(value: str) -> pendulum.DateTime:
    if not _STORAGE_TIME_RE.fullmatch(value):
        msg = "State timestamp must use fixed-width UTC format"
        raise ValueError(msg)
    return pendulum.from_format(value, _TIME_FORMAT, tz="UTC")


def _article_from_row(row: sqlite3.Row) -> Article:
    return Article(
        id=str(row["id"]),
        source_id=str(row["source_id"]),
        source_name=str(row["source_name"]),
        title=str(row["title"]),
        url=str(row["url"]),
        published_at=_parse_time(row["published_at"]),
        content=str(row["content"]),
        is_verbatim=bool(row["is_verbatim"]),
    )


def _is_str_dict(value: object) -> TypeGuard[dict[str, object]]:
    return isinstance(value, dict) and all(isinstance(k, str) for k in value)


def _stored_notification_payload(value: object) -> dict[str, object] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = "Stored notification payload must be JSON text"
        raise ValueError(msg)  # noqa: TRY004
    decoded: object = json.loads(value)
    if not _is_str_dict(decoded):
        msg = "Stored notification payload must be an object with string keys"
        raise ValueError(msg)
    return decoded


def _stored_warning(row: sqlite3.Row) -> WeatherWarning:
    raw = row["payload"]
    if not isinstance(raw, str):
        msg = "Stored warning payload must be JSON text"
        raise ValueError(msg)  # noqa: TRY004
    decoded: object = json.loads(raw)
    if not _is_str_dict(decoded):
        msg = "Stored warning payload must be an object with string keys"
        raise ValueError(msg)
    source_ids = decoded.get("source_ids")
    if not isinstance(source_ids, list) or not all(isinstance(s, str) for s in source_ids):
        msg = "Stored warning payload source_ids must be a list of strings"
        raise ValueError(msg)
    fields: dict[str, str] = {}
    for key in ("id", "title", "status", "detail"):
        val = decoded.get(key)
        if not isinstance(val, str):
            msg = f"Stored warning payload {key} must be a string"
            raise ValueError(msg)  # noqa: TRY004
        fields[key] = val
    if fields["id"] != row["id"]:
        msg = "Stored warning payload id must match its row id"
        raise ValueError(msg)
    return WeatherWarning(
        id=fields["id"],
        title=fields["title"],
        status=fields["status"],
        detail=fields["detail"],
        source_ids=tuple(source_ids),
        last_confirmed_at=_parse_time(row["last_confirmed_at"]),
    )


def _stored_surfaces(value: object) -> tuple[ServiceSurface, ...] | None:
    if value is None:
        return None
    if not isinstance(value, str):
        msg = "Stored service-status surfaces must be JSON text"
        raise ValueError(msg)  # noqa: TRY004
    decoded: object = json.loads(value)
    if not isinstance(decoded, list) or not all(isinstance(s, str) for s in decoded):
        msg = "Stored service-status surfaces must be a list of strings"
        raise ValueError(msg)
    try:
        return tuple(ServiceSurface(s) for s in decoded)
    except ValueError as exc:
        msg = "Stored service-status surface is unsupported"
        raise ValueError(msg) from exc


def initialize_state(connection: sqlite3.Connection) -> None:
    connection.executescript(_SCHEMA_SQL)
    cols_cache: dict[str, set[str]] = {}
    for table, column, col_def in _MIGRATIONS:
        if table not in cols_cache:
            cols_cache[table] = {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in cols_cache[table]:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")
    connection.commit()


class SQLiteServiceStatusStore:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self._connection = connection

    def service_status_message_state(self, source_id: str, incident_id: str) -> ServiceStatusMessageState | None:
        row = self._connection.execute(
            """SELECT observed_revision_id, decided_revision_id, should_notify,
            handled_revision_id, handled_title, handled_status, handled_body, handled_surfaces
            FROM service_status_message_state WHERE source_id = ? AND incident_id = ?""",
            (source_id, incident_id),
        ).fetchone()
        if row is None:
            return None
        return ServiceStatusMessageState(
            observed_revision_id=str(row["observed_revision_id"]),
            decided_revision_id=None if row["decided_revision_id"] is None else str(row["decided_revision_id"]),
            should_notify=None if row["should_notify"] is None else bool(row["should_notify"]),
            handled_revision_id=None if row["handled_revision_id"] is None else str(row["handled_revision_id"]),
            handled_title=None if row["handled_title"] is None else str(row["handled_title"]),
            handled_status=None if row["handled_status"] is None else str(row["handled_status"]),
            handled_body=None if row["handled_body"] is None else str(row["handled_body"]),
            handled_surfaces=_stored_surfaces(row["handled_surfaces"]),
        )

    def observe_service_status_message(self, source_id: str, message: ServiceStatusMessage) -> None:
        self._connection.execute(
            """INSERT INTO service_status_message_state(
                source_id, incident_id, observed_revision_id, observed_title,
                observed_status, observed_body, observed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_id, incident_id) DO UPDATE SET
                observed_revision_id = excluded.observed_revision_id,
                observed_title = excluded.observed_title,
                observed_status = excluded.observed_status,
                observed_body = excluded.observed_body,
                observed_at = excluded.observed_at""",
            (
                source_id,
                message.incident_id,
                message.revision_id,
                message.title,
                message.status,
                message.body,
                _storage_time(message.published_at),
            ),
        )
        self._connection.commit()

    def _commit_checked(self, cursor: sqlite3.Cursor, message: str) -> None:
        if cursor.rowcount != 1:
            self._connection.rollback()
            raise RuntimeError(message)
        self._connection.commit()

    def mark_service_status_message_decided(
        self,
        source_id: str,
        incident_id: str,
        revision_id: str,
        *,
        should_notify: bool,
    ) -> None:
        cursor = self._connection.execute(
            """UPDATE service_status_message_state SET decided_revision_id = ?, should_notify = ?
            WHERE source_id = ? AND incident_id = ? AND observed_revision_id = ?""",
            (revision_id, int(should_notify), source_id, incident_id, revision_id),
        )
        self._commit_checked(cursor, "Service-status message changed before its decision was recorded")

    def service_status_delivered_publishers(
        self,
        source_id: str,
        incident_id: str,
        revision_id: str,
    ) -> frozenset[str]:
        rows = self._connection.execute(
            """SELECT publisher_id FROM service_status_message_delivery
            WHERE source_id = ? AND incident_id = ? AND revision_id = ?""",
            (source_id, incident_id, revision_id),
        )
        return frozenset(str(row["publisher_id"]) for row in rows)

    def mark_service_status_message_delivered(
        self,
        source_id: str,
        incident_id: str,
        revision_id: str,
        publisher_id: str,
        delivered_at: pendulum.DateTime,
    ) -> None:
        self._connection.execute(
            """INSERT OR IGNORE INTO service_status_message_delivery(
                source_id, incident_id, revision_id, publisher_id, delivered_at
            ) VALUES (?, ?, ?, ?, ?)""",
            (source_id, incident_id, revision_id, publisher_id, _storage_time(delivered_at)),
        )
        self._connection.commit()

    def mark_service_status_message_handled(
        self,
        source_id: str,
        message: ServiceStatusMessage,
        handled_at: pendulum.DateTime,
    ) -> None:
        cursor = self._connection.execute(
            """UPDATE service_status_message_state SET
                handled_revision_id = ?, handled_title = ?, handled_status = ?,
                handled_body = ?, handled_surfaces = ?, handled_at = ?
            WHERE source_id = ? AND incident_id = ? AND observed_revision_id = ?""",
            (
                message.revision_id,
                message.title,
                message.status,
                message.body,
                json.dumps([s.value for s in message.surfaces], ensure_ascii=False, separators=(",", ":")),
                _storage_time(handled_at),
                source_id,
                message.incident_id,
                message.revision_id,
            ),
        )
        self._commit_checked(cursor, "Service-status message changed before handling was recorded")


class SQLiteStateStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute("PRAGMA foreign_keys = ON")
        initialize_state(self._connection)
        # Service-status methods own transactions and must not run inside commit_result().
        self.service_status = SQLiteServiceStatusStore(self._connection)

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _insert_articles(
        self,
        table: str,
        ts_column: str,
        articles: tuple[Article, ...],
        ts: pendulum.DateTime,
    ) -> None:
        ts_str = _storage_time(ts)
        self._connection.executemany(
            f"INSERT OR IGNORE INTO {table} "  # noqa: S608
            f"(id, source_id, source_name, title, url, published_at, content, is_verbatim, {ts_column}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    a.id,
                    a.source_id,
                    a.source_name,
                    a.title,
                    a.url,
                    _storage_time(a.published_at),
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
        ts_str = _storage_time(recorded_at)
        with self._connection:
            if body is None:
                self._insert_articles("pending_articles", "first_seen_at", articles, recorded_at)
            else:
                self._insert_articles("articles", "processed_at", articles, recorded_at)
                if articles:
                    self._connection.execute(
                        f"DELETE FROM pending_articles WHERE id IN ({_in_clause(len(articles))})",  # noqa: S608
                        tuple(a.id for a in articles),
                    )
            self._connection.executemany(
                """INSERT INTO context_snapshots(
                    source_id, name, url, content, language, history_summary, history_value, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                [
                    (d.id, d.name, d.url, d.content, d.language, d.history_summary, d.history_value, ts_str)
                    for d in context_documents
                ],
            )
            if body is not None:
                encoded_payload = (
                    json.dumps(dict(notification_payload), ensure_ascii=False, separators=(",", ":"))
                    if notification_payload is not None
                    else None
                )
                self._connection.execute(
                    "INSERT INTO briefings(kind, body, published_at, notification_payload) VALUES (?, ?, ?, ?)",
                    (kind, body, ts_str, encoded_payload),
                )
                self._connection.executemany(
                    "INSERT OR IGNORE INTO verbatim_delivery_queue(article_id, silent, queued_at) VALUES (?, ?, ?)",
                    [(a.id, verbatim_silent, ts_str) for a in articles if a.is_verbatim],
                )
            if resolved_warning_ids:
                self._connection.execute(
                    f"DELETE FROM warnings WHERE id IN ({_in_clause(len(resolved_warning_ids))})",  # noqa: S608
                    resolved_warning_ids,
                )
            for w in active_warnings:
                existing = self._connection.execute(
                    "SELECT last_confirmed_at FROM warnings WHERE id = ?", (w.id,)
                ).fetchone()
                confirmed_at = (
                    recorded_at
                    if existing is None or bool(set(w.source_ids) & confirmed)
                    else _parse_time(existing["last_confirmed_at"])
                )
                payload = json.dumps(
                    {"id": w.id, "title": w.title, "status": w.status, "detail": w.detail, "source_ids": w.source_ids},
                    ensure_ascii=False,
                )
                self._connection.execute(
                    """INSERT INTO warnings(id, payload, last_confirmed_at) VALUES (?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET payload = excluded.payload,
                    last_confirmed_at = excluded.last_confirmed_at""",
                    (w.id, payload, _storage_time(confirmed_at)),
                )

    def record_success(self, now: pendulum.DateTime, *, history_hours: int, warning_retention_hours: int) -> None:
        now = require_aware_datetime(now, context="State pruning time")
        hist_cutoff = _storage_time(now.subtract(hours=history_hours))
        warn_cutoff = _storage_time(now.subtract(hours=warning_retention_hours))
        with self._connection:
            self._connection.execute(
                "DELETE FROM articles WHERE processed_at < ? "
                "AND id NOT IN (SELECT article_id FROM verbatim_delivery_queue)",
                (hist_cutoff,),
            )
            self._connection.execute("DELETE FROM briefings WHERE published_at < ?", (hist_cutoff,))
            self._connection.execute("DELETE FROM context_snapshots WHERE observed_at < ?", (hist_cutoff,))
            self._connection.execute("DELETE FROM warnings WHERE last_confirmed_at < ?", (warn_cutoff,))
            self._connection.execute("UPDATE task_health SET consecutive_failures = 0 WHERE singleton = 1")
            self._connection.execute("DELETE FROM task_failure_alert WHERE singleton = 1")

    def known_article_ids(self, ids: tuple[str, ...]) -> set[str]:
        if not ids:
            return set()
        rows = self._connection.execute(f"SELECT id FROM articles WHERE id IN ({_in_clause(len(ids))})", ids)  # noqa: S608
        return {str(row["id"]) for row in rows}

    def pending_articles(self) -> tuple[Article, ...]:
        rows = self._connection.execute("SELECT * FROM pending_articles ORDER BY first_seen_at, published_at")
        return tuple(_article_from_row(row) for row in rows)

    def recent_articles(self, now: pendulum.DateTime, history_hours: int) -> tuple[Article, ...]:
        threshold = _storage_time(
            require_aware_datetime(now, context="Article history time").subtract(hours=history_hours)
        )
        rows = self._connection.execute(
            "SELECT * FROM articles WHERE published_at >= ? ORDER BY published_at", (threshold,)
        )
        return tuple(_article_from_row(row) for row in rows)

    def recent_briefings(self, now: pendulum.DateTime, history_hours: int) -> tuple[BriefingRecord, ...]:
        threshold = _storage_time(
            require_aware_datetime(now, context="Briefing history time").subtract(hours=history_hours)
        )
        rows = self._connection.execute(
            "SELECT kind, body, published_at, notification_payload FROM briefings "
            "WHERE published_at >= ? ORDER BY published_at",
            (threshold,),
        )
        return tuple(
            BriefingRecord(
                kind=str(r["kind"]),
                body=str(r["body"]),
                published_at=_parse_time(str(r["published_at"])),
                notification_payload=_stored_notification_payload(r["notification_payload"]),
            )
            for r in rows
        )

    def has_briefing_between(self, kind: str, start: pendulum.DateTime, end: pendulum.DateTime) -> bool:
        row = self._connection.execute(
            "SELECT 1 FROM briefings WHERE kind = ? AND published_at >= ? AND published_at <= ? LIMIT 1",
            (kind, _storage_time(start), _storage_time(end)),
        ).fetchone()
        return row is not None

    def pending_verbatim_deliveries(self) -> tuple[VerbatimDelivery, ...]:
        rows = self._connection.execute(
            """SELECT articles.*, verbatim_delivery_queue.silent FROM verbatim_delivery_queue
            JOIN articles ON articles.id = verbatim_delivery_queue.article_id
            ORDER BY verbatim_delivery_queue.sequence"""
        )
        return tuple(VerbatimDelivery(article=_article_from_row(row), silent=bool(row["silent"])) for row in rows)

    def acknowledge_verbatim_delivery(self, article_id: str) -> None:
        with self._connection:
            self._connection.execute("DELETE FROM verbatim_delivery_queue WHERE article_id = ?", (article_id,))

    def recent_context_documents(self, now: pendulum.DateTime, history_hours: int) -> tuple[SourceDocument, ...]:
        threshold = _storage_time(
            require_aware_datetime(now, context="Context history time").subtract(hours=history_hours)
        )
        rows = self._connection.execute(
            """SELECT source_id, name, url, content, language, history_summary, history_value
            FROM context_snapshots WHERE observed_at >= ? ORDER BY observed_at""",
            (threshold,),
        )
        return tuple(
            SourceDocument(
                id=str(r["source_id"]),
                name=str(r["name"]),
                url=str(r["url"]),
                content=str(r["content"]),
                language=str(r["language"]),
                history_summary=None if r["history_summary"] is None else str(r["history_summary"]),
                history_value=None if r["history_value"] is None else str(r["history_value"]),
            )
            for r in rows
        )

    def context_budget_sources_requiring_alert(self, fingerprints: dict[str, str]) -> tuple[str, ...]:
        with self._connection:
            if not fingerprints:
                self._connection.execute("DELETE FROM context_budget_alert")
                return ()
            clause = _in_clause(len(fingerprints))
            keys = tuple(fingerprints)
            self._connection.execute(f"DELETE FROM context_budget_alert WHERE source_id NOT IN ({clause})", keys)  # noqa: S608
            rows = self._connection.execute(
                f"SELECT source_id, content_fingerprint FROM context_budget_alert WHERE source_id IN ({clause})",  # noqa: S608
                keys,
            )
            alerted = {str(r["source_id"]): str(r["content_fingerprint"]) for r in rows}
        return tuple(sid for sid, fp in fingerprints.items() if alerted.get(sid) != fp)

    def mark_context_budget_alerted(self, fingerprints: dict[str, str], alerted_at: pendulum.DateTime) -> None:
        ts_str = _storage_time(require_aware_datetime(alerted_at, context="Context budget alert time"))
        with self._connection:
            self._connection.executemany(
                """INSERT INTO context_budget_alert(source_id, content_fingerprint, alerted_at) VALUES (?, ?, ?)
                ON CONFLICT(source_id) DO UPDATE SET
                    content_fingerprint = excluded.content_fingerprint, alerted_at = excluded.alerted_at""",
                [(sid, fp, ts_str) for sid, fp in fingerprints.items()],
            )

    def active_warnings(self, now: pendulum.DateTime, retention_hours: int) -> tuple[WeatherWarning, ...]:
        threshold = _storage_time(
            require_aware_datetime(now, context="Warning retention time").subtract(hours=retention_hours)
        )
        rows = self._connection.execute(
            "SELECT id, payload, last_confirmed_at FROM warnings WHERE last_confirmed_at >= ?", (threshold,)
        )
        return tuple(_stored_warning(row) for row in rows)

    def record_source_check(
        self,
        source_id: str,
        checked_at: pendulum.DateTime,
        latest_at: pendulum.DateTime | None,
    ) -> None:
        self._connection.execute(
            """INSERT INTO source_health(source_id, first_checked_at, last_article_at, stale_alerted_at)
            VALUES (?, ?, ?, NULL)
            ON CONFLICT(source_id) DO UPDATE SET
                stale_alerted_at = CASE
                    WHEN excluded.last_article_at IS NOT NULL
                        AND (source_health.last_article_at IS NULL
                            OR excluded.last_article_at > source_health.last_article_at)
                    THEN NULL ELSE source_health.stale_alerted_at END,
                last_article_at = CASE
                    WHEN source_health.last_article_at IS NULL
                        OR excluded.last_article_at > source_health.last_article_at
                    THEN excluded.last_article_at ELSE source_health.last_article_at END""",
            (source_id, _storage_time(checked_at), _storage_time(latest_at) if latest_at else None),
        )
        self._connection.commit()

    def stale_sources_requiring_alert(
        self,
        source_ids: tuple[str, ...],
        now: pendulum.DateTime,
        stale_hours: int,
    ) -> list[str]:
        if not source_ids:
            return []
        threshold = require_aware_datetime(now, context="Stale source check time").subtract(hours=stale_hours)
        rows = self._connection.execute(
            f"SELECT source_id, first_checked_at, last_article_at, stale_alerted_at "  # noqa: S608
            f"FROM source_health WHERE source_id IN ({_in_clause(len(source_ids))})",
            source_ids,
        )
        by_id = {str(r["source_id"]): r for r in rows}
        return [
            sid
            for sid in source_ids
            if (r := by_id.get(sid)) is not None
            and r["stale_alerted_at"] is None
            and _parse_time(r["last_article_at"] or r["first_checked_at"]) < threshold
        ]

    def _mark_sources_alerted(
        self,
        table: str,
        column: str,
        source_ids: tuple[str, ...],
        alerted_at: pendulum.DateTime,
    ) -> None:
        ts_str = _storage_time(alerted_at)
        if not source_ids:
            return
        self._connection.execute(
            f"UPDATE {table} SET {column} = ? WHERE source_id IN ({_in_clause(len(source_ids))})",  # noqa: S608
            (ts_str, *source_ids),
        )
        self._connection.commit()

    def mark_stale_sources_alerted(self, source_ids: tuple[str, ...], alerted_at: pendulum.DateTime) -> None:
        self._mark_sources_alerted("source_health", "stale_alerted_at", source_ids, alerted_at)

    def record_failure(self) -> int:
        row = self._connection.execute(
            "UPDATE task_health SET consecutive_failures = consecutive_failures + 1 "
            "WHERE singleton = 1 RETURNING consecutive_failures"
        ).fetchone()
        self._connection.commit()
        return int(row["consecutive_failures"])

    def task_failure_requires_alert(self) -> bool:
        return self._connection.execute("SELECT 1 FROM task_failure_alert WHERE singleton = 1").fetchone() is None

    def mark_task_failure_alerted(self, alerted_at: pendulum.DateTime) -> None:
        self._connection.execute(
            "INSERT OR REPLACE INTO task_failure_alert(singleton, alerted_at) VALUES (1, ?)",
            (_storage_time(alerted_at),),
        )
        self._connection.commit()

    def record_rss_fetch_failure(self, source_id: str) -> int:
        row = self._connection.execute(
            """INSERT INTO rss_failure_tracker(source_id, consecutive_failures, failure_alerted_at)
            VALUES (?, 1, NULL)
            ON CONFLICT(source_id) DO UPDATE SET consecutive_failures = consecutive_failures + 1
            RETURNING consecutive_failures""",
            (source_id,),
        ).fetchone()
        self._connection.commit()
        return int(row["consecutive_failures"])

    def record_rss_fetch_success(self, source_id: str) -> None:
        self._connection.execute("DELETE FROM rss_failure_tracker WHERE source_id = ?", (source_id,))
        self._connection.commit()

    def rss_sources_requiring_failure_alert(self, source_ids: tuple[str, ...], threshold: int) -> list[str]:
        if not source_ids:
            return []
        rows = self._connection.execute(
            f"SELECT source_id FROM rss_failure_tracker WHERE source_id IN ({_in_clause(len(source_ids))}) "  # noqa: S608
            "AND consecutive_failures >= ? AND failure_alerted_at IS NULL ORDER BY source_id",
            (*source_ids, threshold),
        )
        return [str(row["source_id"]) for row in rows]

    def mark_rss_failure_alerted(self, source_ids: tuple[str, ...], alerted_at: pendulum.DateTime) -> None:
        self._mark_sources_alerted("rss_failure_tracker", "failure_alerted_at", source_ids, alerted_at)


class SQLiteRuntimeDiagnostics:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path, timeout=_DIAGNOSTIC_BUSY_TIMEOUT)
        self._connection.row_factory = sqlite3.Row
        self._connection.execute(
            "CREATE TABLE IF NOT EXISTS runtime_diagnostics (name TEXT PRIMARY KEY, expires_at TEXT NOT NULL)"
        )
        self._connection.commit()

    def close(self) -> None:
        self._connection.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def enable_rendered_text_logging(self, expires_at: pendulum.DateTime) -> None:
        expires_at = require_aware_datetime(expires_at, context="Rendered text diagnostic expiration")
        self._connection.execute(
            "INSERT INTO runtime_diagnostics(name, expires_at) VALUES (?, ?) "
            "ON CONFLICT(name) DO UPDATE SET expires_at = excluded.expires_at",
            (_RENDERED_TEXT_DIAGNOSTIC, _storage_time(expires_at)),
        )
        self._connection.commit()
        _LOGGER.warning("Sensitive rendered text diagnostic logging enabled until %s", expires_at.to_iso8601_string())

    def disable_rendered_text_logging(self) -> None:
        self._connection.execute("DELETE FROM runtime_diagnostics WHERE name = ?", (_RENDERED_TEXT_DIAGNOSTIC,))
        self._connection.commit()
        _LOGGER.warning("Sensitive rendered text diagnostic logging disabled")

    def rendered_text_logging_until(self, now: pendulum.DateTime | None = None) -> pendulum.DateTime | None:
        current = require_aware_datetime(now or pendulum.now("UTC"), context="Rendered text diagnostic check time")
        row = self._connection.execute(
            "SELECT expires_at FROM runtime_diagnostics WHERE name = ?", (_RENDERED_TEXT_DIAGNOSTIC,)
        ).fetchone()
        if row is None:
            return None
        expires_at = _parse_time(str(row["expires_at"]))
        if expires_at > current:
            return expires_at
        self._connection.execute("DELETE FROM runtime_diagnostics WHERE name = ?", (_RENDERED_TEXT_DIAGNOSTIC,))
        self._connection.commit()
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
    if not _ROOT_LOGGER.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(formatter)
        _ROOT_LOGGER.addHandler(handler)
    _ROOT_LOGGER.setLevel(logging.DEBUG if debug else logging.INFO)
    _ROOT_LOGGER.propagate = False
    if not logging.root.handlers:
        root_handler = logging.StreamHandler(sys.stderr)
        root_handler.setFormatter(formatter)
        logging.root.addHandler(root_handler)
    logging.root.setLevel(logging.WARNING)
    for handler in logging.root.handlers:
        handler.setLevel(logging.WARNING)
    for name in SENSITIVE_SDK_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)


@contextmanager
def runtime_diagnostics(path: Path) -> Iterator[RenderedTextDiagnostics | None]:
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
        msg = f"Unsupported rendered text diagnostics action: {action}"
        raise ValueError(msg)
    validated_duration: int | None = None
    if action == "enable":
        if duration_seconds is None:
            msg = "Rendered text diagnostics require a duration"
            raise ValueError(msg)
        if not isinstance(duration_seconds, int) or isinstance(duration_seconds, bool) or duration_seconds <= 0:
            msg = "Rendered text diagnostics duration must be a positive integer"
            raise ValueError(msg)
        validated_duration = duration_seconds
    elif duration_seconds is not None:
        msg = "Rendered text diagnostics duration is only valid for enable"
        raise ValueError(msg)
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
        else:
            expires = diagnostics.rendered_text_logging_until()
            if expires is None:
                print("Rendered text diagnostic logging is disabled")  # noqa: T201
            else:
                print(  # noqa: T201
                    f"Rendered text diagnostic logging is enabled until {expires.to_iso8601_string()}; "
                    "rendered bodies require DEBUG logging"
                )
