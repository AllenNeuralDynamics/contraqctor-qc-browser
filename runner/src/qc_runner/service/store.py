"""The service's state, in one SQLite file: runs, settings, the versions already reported, the sessions queued for a
re-run, the daily reports and which platforms are paused."""

import datetime
import json
import sqlite3
import threading
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

UTC = datetime.UTC

SCHEDULED, MANUAL, RETRY = "scheduled", "manual", "retry"
NIGHTLY = "nightly"
"""The trigger of the daily passes of earlier versions, still found in old state files."""
RUNNING, FINISHED, SKIPPED, FAILED, STOPPED = "running", "finished", "skipped", "failed", "stopped"

REPORTS_KEPT = datetime.timedelta(days=90)
"""How long daily reports are kept."""
NOTIFICATIONS = "notifications.since"
"""Setting: when the Teams notifications were turned on (ISO time); empty or absent while they are off."""
RUNS_KEPT = datetime.timedelta(days=90)
"""How long runs are kept (with their logs and retry files, which :class:`~.runs.RunManager` deletes)."""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    trigger TEXT NOT NULL,
    status TEXT NOT NULL,
    started TEXT NOT NULL,
    ended TEXT,
    dry_run INTEGER NOT NULL DEFAULT 0,
    pending INTEGER,
    planned INTEGER,
    done INTEGER NOT NULL DEFAULT 0,
    sessions_processed INTEGER NOT NULL DEFAULT 0,
    problems INTEGER NOT NULL DEFAULT 0,
    runner_errors INTEGER NOT NULL DEFAULT 0,
    exit_code INTEGER,
    failing_ids TEXT NOT NULL DEFAULT '[]',
    retry_ids TEXT NOT NULL DEFAULT '[]',
    note TEXT,
    log_tail TEXT NOT NULL DEFAULT '',
    pid INTEGER,
    failure_reasons TEXT NOT NULL DEFAULT '{}',
    attempts INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS runs_platform ON runs (platform, id);
CREATE TABLE IF NOT EXISTS settings (
    platform TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (platform, key)
);
CREATE TABLE IF NOT EXISTS notified_versions (
    platform TEXT NOT NULL,
    version TEXT NOT NULL,
    notified TEXT NOT NULL,
    PRIMARY KEY (platform, version)
);
CREATE TABLE IF NOT EXISTS queued (
    platform TEXT NOT NULL,
    session_id TEXT NOT NULL,
    queued TEXT NOT NULL,
    PRIMARY KEY (platform, session_id)
);
CREATE TABLE IF NOT EXISTS reports (
    platform TEXT NOT NULL,
    day TEXT NOT NULL,
    report TEXT,
    sent_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_attempt TEXT,
    error TEXT,
    skipped TEXT,
    PRIMARY KEY (platform, day)
);
CREATE TABLE IF NOT EXISTS paused (
    platform TEXT PRIMARY KEY,
    since TEXT NOT NULL
);
"""

_JSON_LISTS = ("failing_ids", "retry_ids")
_JSON_DICTS = ("failure_reasons",)
_ADDED_COLUMNS = {
    "runs": {"failure_reasons": "TEXT NOT NULL DEFAULT '{}'", "attempts": "INTEGER NOT NULL DEFAULT 1"},
    "reports": {"skipped": "TEXT"},
}
"""Columns added after the first release, by table, added to an older state file when it is opened."""


_COLUMNS_BUT_LOG = ", ".join(
    [
        "id", "platform", "trigger", "status", "started", "ended", "dry_run", "pending", "planned", "done",
        "sessions_processed", "problems", "runner_errors", "exit_code", "failing_ids", "retry_ids", "note", "pid",
        "failure_reasons", "attempts",
    ]
)  # fmt: skip
"""Every column of ``runs`` but ``log_tail``, which can be long."""


def now() -> datetime.datetime:
    return datetime.datetime.now(UTC)


def _text(value: datetime.datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _time(value: str | None) -> datetime.datetime | None:
    return None if value is None else datetime.datetime.fromisoformat(value)


@dataclass
class Run:
    id: int
    platform: str
    trigger: str
    status: str
    started: datetime.datetime
    ended: datetime.datetime | None = None
    dry_run: bool = False
    pending: int | None = None
    planned: int | None = None
    done: int = 0
    sessions_processed: int = 0
    problems: int = 0
    runner_errors: int = 0
    exit_code: int | None = None
    failing_ids: list[str] = field(default_factory=list)
    retry_ids: list[str] = field(default_factory=list)
    note: str | None = None
    log_tail: str = ""
    pid: int | None = None
    failure_reasons: dict[str, str] = field(default_factory=dict)
    """Why each session the run could not process failed: ``"runner error: <text>"`` or ``"timed out"``."""
    attempts: int = 1
    """How many scheduled starts in a row failed this same way (a row that could not start, repeated); ``ended`` is
    the last one."""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Run":
        data = dict(row)
        for name in _JSON_LISTS:
            data[name] = json.loads(data[name] or "[]")
        for name in _JSON_DICTS:
            data[name] = json.loads(data[name] or "{}")
        data["started"] = _time(data["started"])
        data["ended"] = _time(data["ended"])
        data["dry_run"] = bool(data["dry_run"])
        return cls(**data)

    def as_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "platform": self.platform,
            "trigger": self.trigger,
            "status": self.status,
            "started": _text(self.started),
            "ended": _text(self.ended),
            "dry_run": self.dry_run,
            "pending": self.pending,
            "planned": self.planned,
            "done": self.done,
            "sessions_processed": self.sessions_processed,
            "problems": self.problems,
            "runner_errors": self.runner_errors,
            "exit_code": self.exit_code,
            "failing_ids": self.failing_ids,
            "retry_ids": self.retry_ids,
            "note": self.note,
            "attempts": self.attempts,
        }


class Store:
    """The SQLite state file ``<data dir>/state.sqlite``. Every call opens its own connection, so it is thread-safe."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write = threading.Lock()
        with self._connect() as db:
            db.executescript(_SCHEMA)
            for table, added in _ADDED_COLUMNS.items():
                columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
                for name, definition in added.items():
                    if name not in columns:
                        db.execute(f"ALTER TABLE {table} ADD COLUMN {name} {definition}")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    # Runs.

    def create_run(self, platform: str, trigger: str, *, status: str = RUNNING, **fields: Any) -> Run:
        started = fields.pop("started", None) or now()
        with self._write, self._connect() as db:
            cursor = db.execute(
                "INSERT INTO runs (platform, trigger, status, started) VALUES (?, ?, ?, ?)",
                (platform, trigger, status, _text(started)),
            )
            run_id = cursor.lastrowid
        if fields:
            self.update_run(run_id, **fields)
        run = self.run(run_id)
        assert run is not None
        return run

    def update_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        values = []
        for name, value in fields.items():
            if name in _JSON_LISTS:
                value = json.dumps(list(value))
            elif name in _JSON_DICTS:
                value = json.dumps(dict(value))
            elif isinstance(value, datetime.datetime):
                value = _text(value)
            elif isinstance(value, bool):
                value = int(value)
            values.append(value)
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self._write, self._connect() as db:
            db.execute(f"UPDATE runs SET {columns} WHERE id = ?", (*values, run_id))

    def delete_run(self, run_id: int) -> None:
        with self._write, self._connect() as db:
            db.execute("DELETE FROM runs WHERE id = ?", (run_id,))

    def run(self, run_id: int, platform: str | None = None) -> Run | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        run = None if row is None else Run.from_row(row)
        return None if run is None or (platform is not None and run.platform != platform) else run

    def runs(self, platform: str, limit: int = 20, offset: int = 0) -> list[Run]:
        """The platform's runs, newest first: ``limit`` of them after the newest ``offset``."""
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM runs WHERE platform = ? ORDER BY id DESC LIMIT ? OFFSET ?", (platform, limit, offset)
            ).fetchall()
        return [Run.from_row(row) for row in rows]

    def count_runs(self, platform: str) -> int:
        with self._connect() as db:
            return db.execute("SELECT COUNT(*) FROM runs WHERE platform = ?", (platform,)).fetchone()[0]

    def last_run(self, platform: str, *, completed: bool = False) -> Run | None:
        """The newest run; with ``completed``, the newest real (not dry, not skipped) run that ended."""
        query = "SELECT * FROM runs WHERE platform = ?"
        if completed:
            query += " AND status IN ('finished', 'failed', 'stopped') AND dry_run = 0"
        with self._connect() as db:
            row = db.execute(query + " ORDER BY id DESC LIMIT 1", (platform,)).fetchone()
        return None if row is None else Run.from_row(row)

    def runs_ended_since(self, platform: str, since: datetime.datetime) -> list[Run]:
        """The real (not dry) runs of a platform that ended at or after ``since``, oldest first, without their log
        tail (``log_tail`` is empty)."""
        with self._connect() as db:
            rows = db.execute(
                f"SELECT {_COLUMNS_BUT_LOG}, '' AS log_tail FROM runs "
                "WHERE platform = ? AND dry_run = 0 AND ended IS NOT NULL AND ended >= ? ORDER BY id",
                (platform, _text(since)),
            ).fetchall()
        return [Run.from_row(row) for row in rows]

    def prune_runs(self, before: datetime.datetime) -> list[int]:
        """Deletes the runs that started before ``before`` (and are not running); returns their ids."""
        with self._write, self._connect() as db:
            ids = [
                row["id"]
                for row in db.execute(
                    "SELECT id FROM runs WHERE started < ? AND status != ?", (_text(before), RUNNING)
                ).fetchall()
            ]
            db.executemany("DELETE FROM runs WHERE id = ?", [(run_id,) for run_id in ids])
        return ids

    def runs_with_status(self, status: str) -> list[Run]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM runs WHERE status = ? ORDER BY id", (status,)).fetchall()
        return [Run.from_row(row) for row in rows]

    # Settings.

    def setting(self, platform: str, key: str, default: str | None = None) -> str | None:
        with self._connect() as db:
            row = db.execute("SELECT value FROM settings WHERE platform = ? AND key = ?", (platform, key)).fetchone()
        return default if row is None else row["value"]

    def set_setting(self, platform: str, key: str, value: str) -> None:
        with self._write, self._connect() as db:
            db.execute(
                "INSERT INTO settings (platform, key, value) VALUES (?, ?, ?) "
                "ON CONFLICT (platform, key) DO UPDATE SET value = excluded.value",
                (platform, key, value),
            )

    def notifications_since(self, platform: str) -> datetime.datetime | None:
        """When the Teams notifications were turned on, or None while they are off (the default)."""
        return _time(self.setting(platform, NOTIFICATIONS) or None)

    def set_notifications(self, platform: str, on: bool, at: datetime.datetime | None = None) -> None:
        """Turns the Teams notifications on (from ``at``, now by default; keeping the first time if already on) or
        off."""
        if not on:
            self.set_setting(platform, NOTIFICATIONS, "")
        elif self.notifications_since(platform) is None:
            self.set_setting(platform, NOTIFICATIONS, _text(at or now()))

    # Versions already reported.

    def notified_versions(self, platform: str) -> set[str]:
        with self._connect() as db:
            rows = db.execute("SELECT version FROM notified_versions WHERE platform = ?", (platform,)).fetchall()
        return {row["version"] for row in rows}

    def add_notified_versions(self, platform: str, versions: Iterable[str]) -> None:
        stamp = _text(now())
        with self._write, self._connect() as db:
            db.executemany(
                "INSERT OR IGNORE INTO notified_versions (platform, version, notified) VALUES (?, ?, ?)",
                [(platform, version, stamp) for version in versions],
            )

    # Sessions queued for a re-run.

    def queue(self, platform: str, session_ids: Iterable[str]) -> int:
        stamp = _text(now())
        with self._write, self._connect() as db:
            before = db.total_changes
            db.executemany(
                "INSERT OR IGNORE INTO queued (platform, session_id, queued) VALUES (?, ?, ?)",
                [(platform, session_id, stamp) for session_id in session_ids],
            )
            return db.total_changes - before

    def queued(self, platform: str) -> dict[str, datetime.datetime]:
        with self._connect() as db:
            rows = db.execute("SELECT session_id, queued FROM queued WHERE platform = ?", (platform,)).fetchall()
        return {row["session_id"]: _time(row["queued"]) for row in rows}

    def dequeue(self, platform: str, session_ids: Iterable[str]) -> None:
        with self._write, self._connect() as db:
            db.executemany(
                "DELETE FROM queued WHERE platform = ? AND session_id = ?",
                [(platform, session_id) for session_id in session_ids],
            )

    # Daily reports.

    def save_report(
        self,
        platform: str,
        day: datetime.date,
        report_json: str | None,
        sent_at: datetime.datetime | None = None,
        *,
        attempt_at: datetime.datetime | None = None,
        error: str | None = None,
        skipped: str | None = None,
    ) -> None:
        """Stores the report of a day (its figures as JSON), and whether and when it was sent.

        ``attempt_at`` counts a send attempt made then (``error`` is its scrubbed failure, None when it was sent).
        ``skipped`` says why the day was evaluated but nothing sent (``"no new problems"``). A given ``report_json``,
        ``sent_at`` or ``skipped`` replaces the stored one; None keeps it. Reports older than ``REPORTS_KEPT`` are
        pruned.
        """
        attempted = attempt_at is not None
        with self._write, self._connect() as db:
            db.execute(
                "INSERT INTO reports (platform, day, report, sent_at, attempts, last_attempt, error, skipped) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT (platform, day) DO UPDATE SET "
                "report = COALESCE(excluded.report, report), sent_at = COALESCE(excluded.sent_at, sent_at), "
                "skipped = COALESCE(excluded.skipped, skipped), "
                "attempts = attempts + excluded.attempts, "
                "last_attempt = COALESCE(excluded.last_attempt, last_attempt), "
                "error = CASE WHEN excluded.attempts > 0 THEN excluded.error ELSE error END",
                (
                    platform,
                    day.isoformat(),
                    report_json,
                    _text(sent_at),
                    int(attempted),
                    _text(attempt_at),
                    error if attempted else None,
                    skipped,
                ),
            )
            db.execute(
                "DELETE FROM reports WHERE platform = ? AND day < ?",
                (platform, (day - REPORTS_KEPT).isoformat()),
            )

    def report(self, platform: str, day: datetime.date) -> "StoredReport | None":
        with self._connect() as db:
            row = db.execute(
                "SELECT * FROM reports WHERE platform = ? AND day = ?", (platform, day.isoformat())
            ).fetchone()
        return None if row is None else StoredReport.from_row(row)

    def previous_report(self, platform: str, before_day: datetime.date, *, sent: bool = False) -> "StoredReport | None":
        """The newest stored report (with figures) of a day before ``before_day``; with ``sent``, the newest one that
        was sent."""
        query = "SELECT * FROM reports WHERE platform = ? AND day < ? AND day >= ? AND report IS NOT NULL"
        if sent:
            query += " AND sent_at IS NOT NULL"
        oldest = (before_day - REPORTS_KEPT).isoformat()  # older ones are about to be dropped: never compared with
        with self._connect() as db:
            row = db.execute(
                query + " ORDER BY day DESC LIMIT 1", (platform, before_day.isoformat(), oldest)
            ).fetchone()
        return None if row is None else StoredReport.from_row(row)

    # Pause.

    def paused(self, platform: str) -> datetime.datetime | None:
        """When the platform was paused, or None when it is not."""
        with self._connect() as db:
            row = db.execute("SELECT since FROM paused WHERE platform = ?", (platform,)).fetchone()
        return None if row is None else _time(row["since"])

    def set_paused(self, platform: str, paused: bool) -> None:
        """Pauses (keeping the first pause time) or resumes a platform."""
        with self._write, self._connect() as db:
            if paused:
                db.execute("INSERT OR IGNORE INTO paused (platform, since) VALUES (?, ?)", (platform, _text(now())))
            else:
                db.execute("DELETE FROM paused WHERE platform = ?", (platform,))


@dataclass
class StoredReport:
    """A daily report as stored: its figures (``DailyReport.as_json()``), and its sending."""

    platform: str
    day: datetime.date
    report: dict[str, Any] | None
    sent_at: datetime.datetime | None
    attempts: int
    last_attempt: datetime.datetime | None
    error: str | None
    skipped: str | None = None
    """Why the day was evaluated and nothing sent (``"no new problems"``), or None."""

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "StoredReport":
        return cls(
            platform=row["platform"],
            day=datetime.date.fromisoformat(row["day"]),
            report=json.loads(row["report"]) if row["report"] else None,
            sent_at=_time(row["sent_at"]),
            attempts=row["attempts"],
            last_attempt=_time(row["last_attempt"]),
            error=row["error"],
            skipped=row["skipped"],
        )
