"""Persistent state for the daily Teams digest."""

import json
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from qc_runner.reporting.report import DailyReport


class Store:
    def __init__(self, path: Path):
        self.path = path
        with closing(sqlite3.connect(path)) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS digests (
                    day TEXT PRIMARY KEY, sent INTEGER NOT NULL, reports TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notified_versions (
                    pipeline TEXT PRIMARY KEY, versions TEXT NOT NULL
                );
            """)

    def evaluated(self, day: date) -> bool:
        with closing(sqlite3.connect(self.path)) as db:
            return db.execute("SELECT 1 FROM digests WHERE day = ?", (day.isoformat(),)).fetchone() is not None

    def previous_reports(self, day: date) -> dict[str, DailyReport]:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute(
                "SELECT reports FROM digests WHERE sent = 1 AND day < ? ORDER BY day DESC LIMIT 1",
                (day.isoformat(),),
            ).fetchone()
        if row is None:
            return {}
        return {pipeline: DailyReport.from_json(report) for pipeline, report in json.loads(row[0]).items()}

    def notified_versions(self, pipeline: str) -> set[str] | None:
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT versions FROM notified_versions WHERE pipeline = ?", (pipeline,)).fetchone()
        return set(json.loads(row[0])) if row is not None else None

    def save(self, day: date, reports: dict[str, DailyReport], *, sent: bool, versions: dict[str, list[str]]) -> None:
        payload = json.dumps({pipeline: report.as_json() for pipeline, report in reports.items()})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO digests (day, sent, reports) VALUES (?, ?, ?)", (day.isoformat(), sent, payload))
            db.executemany(
                "INSERT OR REPLACE INTO notified_versions VALUES (?, ?)",
                [(pipeline, json.dumps(values)) for pipeline, values in versions.items()],
            )
            db.execute(
                "DELETE FROM digests WHERE day < ? AND day IS NOT (SELECT MAX(day) FROM digests WHERE sent = 1)",
                ((day - timedelta(days=90)).isoformat(),),
            )
