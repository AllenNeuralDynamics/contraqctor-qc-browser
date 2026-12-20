"""The read-only queries behind the MCP endpoint (:mod:`qc_runner.service.mcp_server`).

The sessions and their check results come from the platform's cache (its ``sessions`` and ``results`` tables, latest
QC of each session only). The subject, rig, experimenter and date of a session are the ones its QC took from the
session's metadata; the session id is never parsed. The raw data location and the acquisition date of a session not
QC'd yet come from discovery (the metadata database).

Every input is checked here: strings are at most :data:`MAX_TEXT` characters, dates are ``YYYY-MM-DD``, ``limit`` is
clamped to ``1..MAX_LIMIT``. Filters compare values in Python or with ``pyarrow.compute``; no query text is ever built
from an input. A :class:`QueryError` carries a message meant for the client; nothing else is shown to it.
"""

import datetime
import logging
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

import pyarrow as pa
import pyarrow.compute as pc

from qc_runner.platforms import Platform, filter_supported
from qc_runner.service.report import DailyReport, data_root
from qc_runner.service.stats import (
    Snapshot,
    cache_parts,
    read_cache_part,
    unsupported_versions,
    version_buckets,
)
from qc_runner.service.store import now

logger = logging.getLogger(__name__)

MAX_TEXT = 200
"""Longest string accepted for any input."""
DEFAULT_LIMIT = 50
MAX_LIMIT = 500
MAX_RESULTS = 500
"""Most check results a :func:`get_session` answer lists."""
MAX_MESSAGE = 2000
"""Longest check message returned (longer ones are cut)."""
STATUSES = ("passed", "failed", "error", "warning", "has-problems")
PROBLEMS = ("failed", "error")
NOT_PASSED = ("failed", "error", "warning")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")

SESSION_COLUMNS = (
    "run_id",
    "session_id",
    "asset_name",
    "location",
    "created",
    "contract_name",
    "contract_version",
    "contraqctor_version",
    "passed",
    "failed",
    "warning",
    "skipped",
    "error",
    "subject_id",
    "session_name",
    "session_date",
    "rig_name",
    "experimenter",
)
RESULT_COLUMNS = (
    "run_id",
    "session_id",
    "key",
    "group",
    "suite",
    "test",
    "stream_path",
    "instance",
    "status",
    "message",
)


class QueryError(ValueError):
    """A request that cannot be answered; its message is shown to the client."""


# Inputs.


def text(name: str, value: Any, *, required: bool = False) -> str | None:
    """``value`` stripped, None when empty (an error when ``required``), an error when longer than ``MAX_TEXT``."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise QueryError(f"{name} is required.")
        return None
    if not isinstance(value, str):
        raise QueryError(f"{name} must be a string.")
    if len(value) > MAX_TEXT:
        raise QueryError(f"{name} is too long: at most {MAX_TEXT} characters.")
    return value.strip()


def iso_date(name: str, value: Any) -> datetime.date | None:
    """A ``YYYY-MM-DD`` date, or None."""
    value = text(name, value)
    if value is None:
        return None
    if not DATE.fullmatch(value):
        raise QueryError(f"{name} must be a date as YYYY-MM-DD.")
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        raise QueryError(f"{name} must be a date as YYYY-MM-DD.") from None


def clamp_limit(value: Any) -> int:
    """``value`` as an int within ``1..MAX_LIMIT`` (``DEFAULT_LIMIT`` when missing)."""
    if value is None:
        return DEFAULT_LIMIT
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryError("limit must be a whole number.")
    return min(max(value, 1), MAX_LIMIT)


def status_of(value: Any) -> str | None:
    value = text("status", value)
    if value is not None and value not in STATUSES:
        raise QueryError(f"status must be one of {', '.join(STATUSES)}.")
    return value


# The cache.


@dataclass
class CacheData:
    """The latest QC of each session in a platform's cache."""

    sessions: dict[str, dict[str, Any]]
    """The ``sessions`` row of each session's latest QC, by session id."""
    results: pa.Table
    """The ``results`` rows of those QCs, with a ``name`` column: the key without its location
    (``"{suite}.{test}"``)."""


def _empty_results() -> pa.Table:
    return pa.table({name: pa.array([], pa.string()) for name in (*RESULT_COLUMNS, "name")})


def _results_part(table: pa.Table) -> pa.Table:
    """A ``results`` part with every column of ``RESULT_COLUMNS`` (older parts may lack some), as strings."""
    for name in RESULT_COLUMNS:
        if name not in table.column_names:
            table = table.append_column(name, pa.nulls(table.num_rows, pa.string()))
    return table.select(list(RESULT_COLUMNS))


def build_cache_data(session_parts: Iterable[pa.Table], result_parts: Iterable[pa.Table]) -> CacheData:
    """The latest QC of each session (greatest ``created``) over the ``sessions`` parts, with its ``results`` rows."""
    sessions: dict[str, dict[str, Any]] = {}
    for part in session_parts:
        for record in part.to_pylist():
            session_id = record.get("session_id")
            if not session_id:
                continue
            kept = sessions.get(session_id)
            if kept is None or _created(record) > _created(kept):
                sessions[session_id] = record
    runs = pa.array([record.get("run_id") for record in sessions.values()], pa.string())
    pieces = [part.filter(pc.is_in(part["run_id"], value_set=runs)) for part in result_parts]
    if not pieces:
        return CacheData(sessions, _empty_results())
    results = pa.concat_tables(pieces, promote_options="default")
    names = [key.split(" @ ")[0] if key else None for key in results["key"].to_pylist()]
    return CacheData(sessions, results.append_column("name", pa.array(names, pa.string())))


def read_table_part(root: Any, table: str, part: str) -> pa.Table:
    """One cache part of ``table`` (``sessions`` or ``results``) with the columns the tools use.

    Raises:
        RuntimeError: If the part cannot be read.
    """
    if table == "sessions":
        return read_cache_part(root, part, SESSION_COLUMNS)
    return _results_part(read_cache_part(root, part, RESULT_COLUMNS))


def read_cache_data(root: Any, tables: dict[str, list[str]]) -> CacheData:
    """Reads the latest QC of each session from the cache parts ``tables`` under ``root``.

    Raises:
        RuntimeError: If a part cannot be read.
    """
    return build_cache_data(
        [read_table_part(root, "sessions", part) for part in tables.get("sessions", [])],
        [read_table_part(root, "results", part) for part in tables.get("results", [])],
    )


def _created(record: dict[str, Any]) -> float:
    created = record.get("created")
    return created.timestamp() if created is not None else float("-inf")


TABLES = ("sessions", "results")


@dataclass
class CacheTables:
    """The :class:`CacheData` of each platform.

    Cache parts never change once written, so each is read once and kept while the manifest lists it: a new part
    (the runner appends one per pass) costs one read, and the parts a compaction removed are dropped. The latest QC of
    each session is worked out again over the kept parts only when the manifest lists other parts. Each platform has
    its own lock.
    """

    reader: Callable[[Any, str, str], pa.Table] = read_table_part
    _parts: dict[str, dict[tuple[str, str], pa.Table]] = field(default_factory=dict)
    _data: dict[str, tuple[tuple, CacheData]] = field(default_factory=dict)
    _locks: dict[str, threading.Lock] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def _platform_lock(self, platform_id: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(platform_id, threading.Lock())

    def get(self, platform: Platform) -> CacheData:
        root, tables = cache_parts(platform.cache)
        listed = {table: list(tables.get(table, [])) for table in TABLES}
        key = tuple(tuple(listed[table]) for table in TABLES)
        with self._platform_lock(platform.id):
            kept = self._data.get(platform.id)
            if kept is not None and kept[0] == key:
                return kept[1]
            wanted = {(table, part) for table in TABLES for part in listed[table]}
            parts = {
                name: table for name, table in self._parts.get(platform.id, {}).items() if name in wanted
            }  # drop the parts no longer listed
            for table in TABLES:
                for part in listed[table]:
                    if (table, part) not in parts:
                        parts[(table, part)] = self.reader(root, table, part)
            self._parts[platform.id] = parts
            data = build_cache_data(
                [parts[("sessions", part)] for part in listed["sessions"]],
                [parts[("results", part)] for part in listed["results"]],
            )
            self._data[platform.id] = (key, data)
            return data


# Answers.


def _iso(value: datetime.datetime | datetime.date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _day(value: datetime.datetime | None, tz: datetime.tzinfo | None) -> datetime.date | None:
    """The local date of a time in ``tz`` (the system's zone when None), as the daily report counts days; a naive
    time is UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.UTC)
    return value.astimezone(tz).date()


def session_viewer_url(viewer_url: str | None, platform: Platform, session_id: str) -> str | None:
    """The viewer showing one session of the platform's output."""
    if not viewer_url:
        return None
    pairs = []
    root = data_root(platform.output)
    if root is not None:
        pairs.append(("root", root))
    pairs.append(("session", session_id))
    query = urlencode(pairs, quote_via=lambda value, *args: quote(value, safe=""))
    return f"{viewer_url}{'&' if '?' in viewer_url else '?'}{query}"


def _cut(message: str | None) -> str | None:
    if message is None or len(message) <= MAX_MESSAGE:
        return message
    return message[:MAX_MESSAGE] + "..."


def _session_date(record: dict[str, Any], discovered: dict[str, datetime.datetime | None]) -> datetime.datetime | None:
    return record.get("session_date") or discovered.get(record["session_id"])


def _session_summary(
    record: dict[str, Any], discovered: dict[str, datetime.datetime | None], viewer: str | None, platform: Platform
) -> dict[str, Any]:
    return {
        "session_id": record["session_id"],
        "subject_id": record.get("subject_id"),
        "rig_name": record.get("rig_name"),
        "experimenter": list(record.get("experimenter") or []),
        "session_date": _iso(_session_date(record, discovered)),
        "failed": record.get("failed") or 0,
        "error": record.get("error") or 0,
        "warnings": record.get("warning") or 0,
        "viewer_url": session_viewer_url(viewer, platform, record["session_id"]),
    }


def _newest(record: dict[str, Any], discovered: dict[str, datetime.datetime | None]) -> tuple:
    when = _session_date(record, discovered)
    return (when is not None, when.timestamp() if when is not None else 0.0, record["session_id"])


def _same(value: Any, wanted: str) -> bool:
    return isinstance(value, str) and value.strip().casefold() == wanted.casefold()


def _status_matches(record: dict[str, Any], status: str) -> bool:
    failed, error, warning = (record.get(name) or 0 for name in ("failed", "error", "warning"))
    if status == "failed":
        return failed > 0
    if status == "error":
        return error > 0
    if status == "warning":
        return warning > 0
    if status == "has-problems":
        return failed > 0 or error > 0
    return failed == 0 and error == 0 and warning == 0  # passed


def _result_statuses(status: str | None) -> tuple[str, ...] | None:
    if status is None:
        return None
    return PROBLEMS if status == "has-problems" else (status,)


def _check_rows(results: pa.Table, check: str, statuses: Iterable[str] | None) -> pa.Table:
    """The result rows of ``check`` (matched on its name ``suite.test``, its test or its whole key)."""
    wanted = pa.scalar(check, pa.string())
    mask = pc.or_kleene(
        pc.or_kleene(pc.equal(results["name"], wanted), pc.equal(results["test"], wanted)),
        pc.equal(results["key"], wanted),
    )
    if statuses is not None:
        mask = pc.and_kleene(mask, pc.is_in(results["status"], value_set=pa.array(list(statuses), pa.string())))
    return results.filter(pc.fill_null(mask, False))


def _in_range(
    when: datetime.datetime | None, start: datetime.date | None, end: datetime.date | None, tz: datetime.tzinfo | None
) -> bool:
    if start is None and end is None:
        return True
    day = _day(when, tz)
    if day is None:
        return False
    return (start is None or day >= start) and (end is None or day <= end)


def _date_range(date_from: Any, date_to: Any) -> tuple[datetime.date | None, datetime.date | None]:
    start, end = iso_date("date_from", date_from), iso_date("date_to", date_to)
    if start is not None and end is not None and start > end:
        raise QueryError("date_from is after date_to.")
    return start, end


def find_sessions(
    platform: Platform,
    data: CacheData,
    discovered: dict[str, datetime.datetime | None],
    viewer: str | None,
    *,
    subject: Any = None,
    rig: Any = None,
    experimenter: Any = None,
    date_from: Any = None,
    date_to: Any = None,
    status: Any = None,
    check: Any = None,
    limit: Any = DEFAULT_LIMIT,
    tz: datetime.tzinfo | None = None,
) -> dict[str, Any]:
    """The QC'd sessions matching every filter given, newest first.

    ``subject``, ``rig`` and ``experimenter`` match whole values (ignoring case). The dates bound the session's local
    acquisition date (inclusive; the day in ``tz``, the service's time zone, as the daily report counts days).
    Without ``check``, ``status`` applies to the session's latest QC (``passed``: no failed, error or warning result;
    ``has-problems``: a failed or error one). With ``check``, only the sessions whose latest QC has that check are
    kept, and ``status`` applies to that check's result.
    """
    subject = text("subject", subject)
    rig = text("rig", rig)
    experimenter = text("experimenter", experimenter)
    start, end = _date_range(date_from, date_to)
    status = status_of(status)
    check = text("check", check)
    limit = clamp_limit(limit)

    records: Iterable[dict[str, Any]] = data.sessions.values()
    if check is not None:
        with_check = set(_check_rows(data.results, check, _result_statuses(status))["session_id"].to_pylist())
        records = [record for record in records if record["session_id"] in with_check]
    elif status is not None:
        records = [record for record in records if _status_matches(record, status)]
    matches = [
        record
        for record in records
        if (subject is None or _same(record.get("subject_id"), subject))
        and (rig is None or _same(record.get("rig_name"), rig))
        and (experimenter is None or any(_same(name, experimenter) for name in record.get("experimenter") or []))
        and _in_range(_session_date(record, discovered), start, end, tz)
    ]
    matches.sort(key=lambda record: _newest(record, discovered), reverse=True)
    return {
        "platform": platform.id,
        "sessions": [_session_summary(record, discovered, viewer, platform) for record in matches[:limit]],
        "total": len(matches),
        "truncated": len(matches) > limit,
    }


def failing_check(
    platform: Platform,
    data: CacheData,
    discovered: dict[str, datetime.datetime | None],
    viewer: str | None,
    *,
    check: Any,
    date_from: Any = None,
    date_to: Any = None,
    limit: Any = DEFAULT_LIMIT,
    tz: datetime.tzinfo | None = None,
) -> dict[str, Any]:
    """The sessions whose latest QC has ``check`` failed or errored, newest first, with the check's messages. The
    dates bound the local acquisition date (in ``tz``), as in :func:`find_sessions`."""
    check = text("check", check, required=True)
    start, end = _date_range(date_from, date_to)
    limit = clamp_limit(limit)
    failures: dict[str, list[dict[str, Any]]] = {}
    for row in _check_rows(data.results, check, PROBLEMS).to_pylist():
        failures.setdefault(row["session_id"], []).append(
            {
                "key": row["key"],
                "instance": row["instance"],
                "stream_path": row["stream_path"],
                "status": row["status"],
                "message": _cut(row["message"]),
            }
        )
    records = [
        data.sessions[session_id]
        for session_id in failures
        if session_id in data.sessions
        and _in_range(_session_date(data.sessions[session_id], discovered), start, end, tz)
    ]
    records.sort(key=lambda record: _newest(record, discovered), reverse=True)
    return {
        "platform": platform.id,
        "check": check,
        "sessions": [
            {**_session_summary(record, discovered, viewer, platform), "results": failures[record["session_id"]]}
            for record in records[:limit]
        ],
        "total": len(records),
        "truncated": len(records) > limit,
    }


def results_url(platform: Platform, record: dict[str, Any]) -> str | None:
    location = record.get("location") or record.get("asset_name")
    if not location:
        return None
    return f"{platform.output.rstrip('/')}/{location.strip('/')}/results.json"


def get_session(
    platform: Platform,
    data: CacheData,
    snapshot: Snapshot | None,
    viewer: str | None,
    *,
    session_id: Any,
    include_passed: bool = False,
) -> dict[str, Any]:
    """A session's latest QC: its summary, its check results (those not passed or skipped unless
    ``include_passed``), where its ``results.json`` and raw data are, and its viewer link."""
    session_id = text("session_id", session_id, required=True)
    record = data.sessions.get(session_id)
    row = next((row for row in (snapshot.rows if snapshot else []) if row.session_id == session_id), None)
    if record is None and row is None:
        raise QueryError(f"No session {session_id!r} in {platform.id}: it is neither QC'd nor found by discovery.")
    answer: dict[str, Any] = {
        "platform": platform.id,
        "session_id": session_id,
        "raw_data": row.raw_s3_location if row is not None else None,
        "viewer_url": session_viewer_url(viewer, platform, session_id) if record is not None else None,
    }
    if record is None:
        return {
            **answer,
            "qc": None,
            "note": "Found by discovery but not QC'd yet.",
            "acquired": _iso(row.date),
            "version": row.version,
        }
    discovered = {row.session_id: row.date} if row is not None else {}
    rows = data.results.filter(pc.fill_null(pc.equal(data.results["run_id"], pa.scalar(record["run_id"])), False))
    results = [
        {
            "key": item["key"],
            "group": item["group"],
            "suite": item["suite"],
            "test": item["test"],
            "instance": item["instance"],
            "stream_path": item["stream_path"],
            "status": item["status"],
            "message": _cut(item["message"]),
        }
        for item in rows.to_pylist()
        if include_passed or item["status"] in NOT_PASSED
    ]
    return {
        **answer,
        "qc": {
            "created": _iso(record.get("created")),
            "contraqctor_version": record.get("contraqctor_version"),
            "contract": {"name": record.get("contract_name"), "version": record.get("contract_version")},
            "summary": {name: record.get(name) or 0 for name in ("passed", "failed", "warning", "skipped", "error")},
            "subject_id": record.get("subject_id"),
            "session_name": record.get("session_name"),
            "session_date": _iso(_session_date(record, discovered)),
            "rig_name": record.get("rig_name"),
            "experimenter": list(record.get("experimenter") or []),
        },
        "results_url": results_url(platform, record),
        "results": results[:MAX_RESULTS],
        "results_truncated": len(results) > MAX_RESULTS,
    }


class Tools:
    """The five tools over a running :class:`qc_runner.service.app.Service`."""

    def __init__(self, service: Any, tables: CacheTables | None = None):
        self.service = service
        self.tables = tables or CacheTables()

    def platform(self, value: Any) -> Platform:
        """The platform named ``value``; the first enabled one when None."""
        platforms = self.service.platforms
        value = text("platform", value)
        if value is None:
            return next(iter(platforms.values()))
        if value not in platforms:
            raise QueryError(f"Unknown platform {value!r}; the platforms are: {', '.join(platforms)}.")
        return platforms[value]

    def snapshot(self, platform: Platform, *, required: bool = True) -> Snapshot | None:
        """The platform's sessions as last found, without waiting for a refresh (only for the first load)."""
        snapshots = self.service.snapshots
        snapshot = snapshots.get(platform.id)
        if snapshot is None:  # the first load: wait for it
            snapshot = snapshots.load(platform.id)
        if snapshot is None or snapshot.error is not None:
            snapshot = snapshots.last_good(platform.id)
        if snapshot is None and required:
            raise QueryError("The sessions could not be found yet; try again in a minute.")
        return snapshot

    def data(self, platform: Platform) -> CacheData:
        try:
            return self.tables.get(platform)
        except Exception as error:
            logger.warning("Could not read the cache of %s for MCP: %s", platform.id, error)
            raise QueryError("The QC results could not be read; try again later.") from None

    def viewer(self, platform: Platform) -> str | None:
        return platform.viewer_url or self.service.settings.browser_url

    def _discovered(self, platform: Platform) -> tuple[Snapshot | None, dict[str, datetime.datetime | None]]:
        snapshot = self.snapshot(platform, required=False)
        return snapshot, ({row.session_id: row.date for row in snapshot.rows} if snapshot is not None else {})

    def daily_report(self, date: Any = None, platform: Any = None) -> dict[str, Any]:
        platform = self.platform(platform)
        day = iso_date("date", date)
        reporter = self.service.reporter
        at = now()
        today = reporter.local(at).date()
        if day is None or day == today:
            report = reporter.build(platform.id, at, self.snapshot(platform))
            if report is None:
                raise QueryError("The sessions could not be found yet; try again in a minute.")
            stored = self.service.store.report(platform.id, today)
            return {
                "live": True,
                "sent_at": _iso(stored.sent_at) if stored is not None else None,
                "report": report.as_json(),
            }
        if day > today:
            raise QueryError(f"{day.isoformat()} is in the future; today is {today.isoformat()}.")
        stored = self.service.store.report(platform.id, day)
        if stored is None or stored.report is None:
            raise QueryError(f"No daily report was made for {platform.id} on {day.isoformat()}.")
        return {
            "live": False,
            "sent_at": _iso(stored.sent_at),
            "report": DailyReport.from_json(stored.report).as_json(),
        }

    def find_sessions(self, platform: Any = None, **filters: Any) -> dict[str, Any]:
        platform = self.platform(platform)
        data = self.data(platform)
        _, discovered = self._discovered(platform)
        return find_sessions(platform, data, discovered, self.viewer(platform), tz=self.service.clock.tz, **filters)

    def get_session(self, session_id: Any, include_passed: bool = False, platform: Any = None) -> dict[str, Any]:
        platform = self.platform(platform)
        data = self.data(platform)
        snapshot, _ = self._discovered(platform)
        return get_session(
            platform, data, snapshot, self.viewer(platform), session_id=session_id, include_passed=include_passed
        )

    def failing_check(self, platform: Any = None, **filters: Any) -> dict[str, Any]:
        platform = self.platform(platform)
        data = self.data(platform)
        _, discovered = self._discovered(platform)
        return failing_check(platform, data, discovered, self.viewer(platform), tz=self.service.clock.tz, **filters)

    def backlog_status(self, platform: Any = None) -> dict[str, Any]:
        platform = self.platform(platform)
        service = self.service
        snapshot = self.snapshot(platform)
        supported = filter_supported(platform, snapshot.rows)[0]
        paused = service.store.paused(platform.id)
        return {
            "platform": platform.id,
            "discovery_as_of": _iso(snapshot.loaded),
            "discovered": len(snapshot.rows),
            "qc_done": sum(row.session_id in snapshot.cache for row in snapshot.rows),
            "waiting": len(service.backlog(platform, snapshot)),
            "unsupported": len(snapshot.rows) - len(supported),
            "unsupported_versions": unsupported_versions(platform, snapshot),
            "runner_errors": len(service.manager.retry_ids(platform.id)),
            "versions": [
                bucket.as_json()
                for bucket in version_buckets(platform, snapshot, own_minor=service.pins(platform).own_minor)
            ],
            "paused": paused is not None,
            "paused_since": _iso(paused),
        }
