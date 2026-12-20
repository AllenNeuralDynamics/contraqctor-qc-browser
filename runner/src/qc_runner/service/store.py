"""The service's state, in one SQLite file: runs, notification settings, the versions already notified, and the
sessions queued for a re-run."""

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

NIGHTLY, MANUAL, RETRY = "nightly", "manual", "retry"
RUNNING, FINISHED, SKIPPED, FAILED, STOPPED = "running", "finished", "skipped", "failed", "stopped"

EVENTS = {
    "runner_errors": ("A run ends with runner errors", "with the session ids to retry", True),
    "could_not_start": ("A run could not start or was stopped", "lock held, S3 or credentials failing", True),
    "unsupported_version": ("Sessions arrive with a version this runner can't read", "once per new version", True),
    "daily_summary": ("Daily summary of new problems", "sessions with failures, by rig", False),
}
"""Notification events: key -> (label, detail, enabled by default)."""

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
    pid INTEGER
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
"""

_JSON_LISTS = ("failing_ids", "retry_ids")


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

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> "Run":
        data = dict(row)
        for name in _JSON_LISTS:
            data[name] = json.loads(data[name] or "[]")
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
        }


class Store:
    """The SQLite state file ``<data dir>/state.sqlite``. Every call opens its own connection, so it is thread-safe."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._write = threading.Lock()
        with self._connect() as db:
            db.executescript(_SCHEMA)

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
            elif isinstance(value, datetime.datetime):
                value = _text(value)
            elif isinstance(value, bool):
                value = int(value)
            values.append(value)
        columns = ", ".join(f"{name} = ?" for name in fields)
        with self._write, self._connect() as db:
            db.execute(f"UPDATE runs SET {columns} WHERE id = ?", (*values, run_id))

    def run(self, run_id: int, platform: str | None = None) -> Run | None:
        with self._connect() as db:
            row = db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        run = None if row is None else Run.from_row(row)
        return None if run is None or (platform is not None and run.platform != platform) else run

    def runs(self, platform: str, limit: int = 20) -> list[Run]:
        with self._connect() as db:
            rows = db.execute(
                "SELECT * FROM runs WHERE platform = ? ORDER BY id DESC LIMIT ?", (platform, limit)
            ).fetchall()
        return [Run.from_row(row) for row in rows]

    def last_run(self, platform: str, *, completed: bool = False) -> Run | None:
        """The newest run; with ``completed``, the newest real (not dry, not skipped) run that ended."""
        query = "SELECT * FROM runs WHERE platform = ?"
        if completed:
            query += " AND status IN ('finished', 'failed', 'stopped') AND dry_run = 0"
        with self._connect() as db:
            row = db.execute(query + " ORDER BY id DESC LIMIT 1", (platform,)).fetchone()
        return None if row is None else Run.from_row(row)

    def stop_running(self, note: str) -> int:
        """Marks the runs left ``running`` (by a service that stopped) as stopped; returns how many."""
        with self._write, self._connect() as db:
            cursor = db.execute(
                "UPDATE runs SET status = ?, note = ?, ended = ? WHERE status = ?",
                (STOPPED, note, _text(now()), RUNNING),
            )
            return cursor.rowcount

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

    def toggles(self, platform: str) -> dict[str, bool]:
        return {
            event: self.setting(platform, f"notify.{event}", "1" if default else "0") == "1"
            for event, (_, _, default) in EVENTS.items()
        }

    def set_toggles(self, platform: str, enabled: Iterable[str]) -> None:
        enabled = set(enabled)
        for event in EVENTS:
            self.set_setting(platform, f"notify.{event}", "1" if event in enabled else "0")

    # Versions already notified.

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
