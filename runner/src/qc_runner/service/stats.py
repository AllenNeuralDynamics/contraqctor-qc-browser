"""What the status page shows about the sessions: the backlog, the sessions by acquired version, and the sessions QC'd
by an older runner.

Finding the sessions (a metadata database query) and reading the cache over HTTP take tens of seconds, so both are read
into a :class:`Snapshot` that :class:`Snapshots` keeps for a few minutes and refreshes in the background.
"""

import datetime
import logging
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from contraqctor.qc.results import read_manifest
from packaging.version import InvalidVersion, Version

from qc_runner.discover import SessionRow, _as_path, _newest_per_session, local_session_path
from qc_runner.platforms import UNKNOWN, Platform, filter_supported, minor_of
from qc_runner.runner_errors import RunnerError, flagged, read_runner_errors
from qc_runner.unsupported import read_unsupported, with_unsupported

logger = logging.getLogger(__name__)

UTC = datetime.UTC
CACHE_COLUMNS = ("session_id", "created", "contraqctor_version", "contract_version", "rig_name", "failed", "error")

NEW, RUNNER_ERROR, QUEUED = "New", "Runner error, retry", "Queued for re-run"
ERROR_RETRY = datetime.timedelta(minutes=1)
"""How long a failed load is shown before the next try."""


@dataclass(frozen=True)
class CachedSession:
    """The latest QC of a session in the cache's ``sessions`` table."""

    session_id: str
    created: datetime.datetime | None
    contraqctor_version: str | None = None
    contract_version: str | None = None
    rig_name: str | None = None
    failed: int = 0
    error: int = 0


def cache_parts(cache_root: Any) -> tuple[Any, dict[str, list[str]]]:
    """The cache folder as a path and the parts of each of its tables (none when there is no cache yet).

    Raises:
        RuntimeError: If the manifest cannot be read.
    """
    root = _as_path(cache_root)
    try:
        manifest = read_manifest(root)
    except Exception as error:
        raise RuntimeError(f"Could not read the cache manifest in {cache_root}: {error}") from error
    return root, manifest["tables"]


def read_cache_part(root: Any, part: str, columns: Iterable[str]) -> pa.Table:
    """The ``columns`` of one cache part that it has (older parts may lack some).

    Raises:
        RuntimeError: If the part cannot be read.
    """
    try:
        path = root
        for component in part.split("/"):
            path = path / component
        parquet = pq.ParquetFile(pa.BufferReader(path.read_bytes()))
        return parquet.read(columns=[name for name in columns if name in parquet.schema_arrow.names])
    except Exception as error:
        raise RuntimeError(f"Could not read the cache part {part} in {root}: {error}") from error


def read_cache_sessions(cache_root: Any) -> dict[str, CachedSession]:
    """The latest row (greatest ``created``) of each session in the cache; empty when there is no cache yet.

    Raises:
        RuntimeError: If the manifest or a part listed in it cannot be read.
    """
    root, tables = cache_parts(cache_root)
    latest: dict[str, CachedSession] = {}
    for part in tables["sessions"]:
        records = read_cache_part(root, part, CACHE_COLUMNS).to_pylist()
        for record in records:
            session_id = record.get("session_id")
            if not session_id:
                continue
            row = CachedSession(
                session_id=session_id,
                created=record.get("created"),
                contraqctor_version=record.get("contraqctor_version"),
                contract_version=record.get("contract_version"),
                rig_name=record.get("rig_name"),
                failed=record.get("failed") or 0,
                error=record.get("error") or 0,
            )
            kept = latest.get(session_id)
            if kept is None or _created(row) > _created(kept):
                latest[session_id] = row
    return latest


def _created(row: CachedSession) -> float:
    return row.created.timestamp() if row.created is not None else float("-inf")


@dataclass
class Snapshot:
    """The sessions found for a platform and its cache, as read at ``loaded``."""

    rows: list[SessionRow]
    """The sessions found by the platform's query, with the versions of the unsupported sidecar filled in."""
    cache: dict[str, CachedSession]
    loaded: datetime.datetime
    error: str | None = None
    unsupported: dict[str, str] = field(default_factory=dict)
    """The sessions whose inferred version is unsupported (``runner-unsupported.json``), session_id to version."""
    runner_errors: dict[str, RunnerError] = field(default_factory=dict)
    """The sessions with runner errors, their attempts and flag (``runner-errors.json``)."""
    stale: bool = False

    @property
    def flagged(self) -> dict[str, RunnerError]:
        """The sessions flagged after too many runner errors: never retried automatically. One in the cache is not:
        it was QC'd since (its flag is stale until the next pass forgets it in the sidecar)."""
        return {
            session_id: entry
            for session_id, entry in flagged(self.runner_errors).items()
            if session_id not in self.cache
        }

    def session_versions(self) -> dict[str, str | None]:
        """The version of every session found (an inferred unsupported one where the metadata has none)."""
        return {row.session_id: row.version or self.unsupported.get(row.session_id) for row in self.rows}


def load_snapshot(platform: Platform) -> Snapshot:
    """Finds the platform's sessions (through its query hook) and reads its cache and its unsupported sidecar; a
    failure is kept as ``error`` (an unreadable sidecar is only logged)."""
    loaded = datetime.datetime.now(UTC)
    try:
        rows = _newest_per_session(platform.read_sessions())
    except Exception as error:
        logger.warning("Could not find the sessions of %s: %s", platform.id, error)
        return Snapshot([], {}, loaded, f"Could not find the sessions: {error}")
    try:
        cache = read_cache_sessions(platform.cache)
    except Exception as error:
        logger.warning("Could not read the cache of %s: %s", platform.id, error)
        return Snapshot(rows, {}, loaded, f"Could not read the cache: {error}")
    try:
        unsupported = read_unsupported(platform.cache)
    except Exception as error:
        logger.warning("Could not read the unsupported sessions of %s: %s", platform.id, error)
        unsupported = {}
    runner_errors = read_runner_errors(platform.cache)  # an unreadable sidecar is logged and read as empty
    return Snapshot(
        with_unsupported(rows, unsupported), cache, loaded, unsupported=unsupported, runner_errors=runner_errors
    )


class Snapshots:
    """Snapshots of each platform, kept for ``ttl`` and refreshed in a background thread.

    :meth:`get` never waits for a load: it returns the snapshot it has (possibly older than ``ttl``, while a refresh
    runs) or None while the first one loads. :meth:`load` waits. ``on_load`` is called with each new snapshot.
    """

    def __init__(
        self,
        platforms: dict[str, Platform],
        ttl: datetime.timedelta = datetime.timedelta(minutes=5),
        loader: Callable[[Platform], Snapshot] = load_snapshot,
        on_load: Callable[[Platform, Snapshot], None] | None = None,
    ):
        self.platforms = platforms
        self.ttl = ttl
        self.loader = loader
        self.on_load = on_load
        self._snapshots: dict[str, Snapshot] = {}
        self._good: dict[str, Snapshot] = {}
        self._loading: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()

    def _stale(self, snapshot: Snapshot | None) -> bool:
        if snapshot is None:
            return True
        if snapshot.error is not None:
            # A failed load is kept, with its time, and retried after ERROR_RETRY rather than on every request.
            return self._age(snapshot) >= min(self.ttl, ERROR_RETRY)
        return snapshot.stale or self._age(snapshot) >= self.ttl

    @staticmethod
    def _age(snapshot: Snapshot) -> datetime.timedelta:
        return datetime.datetime.now(UTC) - snapshot.loaded

    def _load(self, platform_id: str) -> None:
        platform = self.platforms[platform_id]
        try:
            snapshot = self.loader(platform)
            with self._lock:
                self._snapshots[platform_id] = snapshot
                if snapshot.error is None:
                    self._good[platform_id] = snapshot
            if self.on_load is not None:
                self.on_load(platform, snapshot)
        except Exception as error:
            logger.exception("Could not load the snapshot of %s.", platform_id)
            failed = Snapshot([], {}, datetime.datetime.now(UTC), f"Could not read the sessions: {error}")
            with self._lock:
                self._snapshots[platform_id] = failed
        finally:
            with self._lock:
                self._loading.pop(platform_id, None)

    def refresh(self, platform_id: str) -> threading.Thread:
        """Starts a background load unless one is running; returns its thread."""
        with self._lock:
            thread = self._loading.get(platform_id)
            if thread is None:
                thread = threading.Thread(
                    target=self._load, args=(platform_id,), daemon=True, name=f"snap-{platform_id}"
                )
                self._loading[platform_id] = thread
                thread.start()
            return thread

    def get(self, platform_id: str) -> Snapshot | None:
        with self._lock:
            snapshot = self._snapshots.get(platform_id)
        if self._stale(snapshot):
            self.refresh(platform_id)
        return snapshot

    def load(self, platform_id: str, *, fresh: bool = False) -> Snapshot | None:
        """Waits for a snapshot: the current one if not stale (and not ``fresh``), else a new one."""
        with self._lock:
            snapshot = self._snapshots.get(platform_id)
        if fresh or self._stale(snapshot):
            self.refresh(platform_id).join()
        with self._lock:
            return self._snapshots.get(platform_id)

    def last_good(self, platform_id: str) -> Snapshot | None:
        """The newest snapshot that loaded without an error (kept while later loads fail), or None."""
        with self._lock:
            return self._good.get(platform_id)

    def loading(self, platform_id: str) -> bool:
        with self._lock:
            return platform_id in self._loading

    def expire(self, platform_id: str) -> None:
        """Marks the snapshot stale, so the next :meth:`get` refreshes it (after a run changed the cache)."""
        with self._lock:
            snapshot = self._snapshots.get(platform_id)
            if snapshot is not None:
                snapshot.stale = True


@dataclass(frozen=True)
class BacklogItem:
    session_id: str
    date: datetime.datetime | None
    version: str | None
    reason: str

    def as_json(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "acquired": self.date.isoformat() if self.date else None,
            "version": self.version,
            "why_waiting": self.reason,
        }


def _newest_first(row: SessionRow) -> tuple[bool, float]:
    return (row.date is not None, row.date.timestamp() if row.date is not None else 0.0)


def backlog(
    platform: Platform,
    snapshot: Snapshot,
    *,
    queued: Iterable[str] = (),
    failing: Iterable[str] = (),
    include_unsupported: bool = False,
) -> list[BacklogItem]:
    """The sessions the next run would process, newest first, one row per session.

    That is the sessions of the table with no QC in the cache, plus the ``queued`` ones, leaving out (like
    ``qc-runner run``) the unsupported versions and the sessions under no mount. Each says why it waits: queued for a
    re-run, a runner error (in the last run, ``failing``, or in back-off), or new. The flagged sessions are not in it:
    no run takes them on until they are retried by hand.
    """
    queued, failing = set(queued), set(failing) | set(snapshot.runner_errors)
    flagged_ids = set(flagged(snapshot.runner_errors))  # held back by the pass, cached or not
    rows = _newest_per_session(snapshot.rows)
    pending = [
        row
        for row in rows
        if (row.session_id not in snapshot.cache or row.session_id in queued) and row.session_id not in flagged_ids
    ]
    if not include_unsupported:
        pending, _ = filter_supported(platform, pending)
    if platform.mounts:
        pending = [row for row in pending if local_session_path(row.raw_s3_location, platform.mounts) is not None]
    pending.sort(key=_newest_first, reverse=True)
    items = []
    for row in pending:
        if row.session_id in queued:
            reason = QUEUED
        elif row.session_id in failing:
            reason = RUNNER_ERROR
        else:
            reason = NEW
        items.append(BacklogItem(row.session_id, row.date, row.version, reason))
    return items


@dataclass
class Bucket:
    """Sessions acquired with one or more consecutive ``major.minor`` versions that share a support label."""

    minors: list[str]
    sessions: int = 0
    qc_done: int = 0
    label: str = UNKNOWN
    supported: bool = True
    versions: dict[str, int] = field(default_factory=dict)

    @property
    def name(self) -> str:
        if not self.minors:
            return UNKNOWN
        return self.minors[0] if len(self.minors) == 1 else f"{self.minors[-1]} to {self.minors[0]}"

    @property
    def share(self) -> float:
        return self.qc_done / self.sessions if self.sessions else 0.0

    def as_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "minors": self.minors,
            "sessions": self.sessions,
            "qc_done": self.qc_done,
            "share": round(self.share, 4),
            "label": self.label,
            "supported": self.supported,
            "versions": self.versions,
        }


def _minor_key(minor: str) -> tuple[int, ...]:
    return tuple(int(part) for part in minor.split("."))


def version_buckets(
    platform: Platform, snapshot: Snapshot, *, own_minor: str | None = None, group: bool = True
) -> list[Bucket]:
    """Sessions by the ``major.minor`` they were acquired with, newest first, with the share QC'd and the support label.

    With ``group``, consecutive minors with the same label are merged, except ``own_minor`` (the version the
    pipeline package itself writes), which keeps its own row. Sessions with no parsable version come last; they are
    supported only when the platform infers versions.
    """
    per_minor: dict[str, Bucket] = {}
    unknown = Bucket([], supported=platform.is_supported(None))
    for session_id, version in snapshot.session_versions().items():
        minor = minor_of(version)
        if minor is None:
            bucket = unknown
        else:
            bucket = per_minor.setdefault(minor, Bucket([minor], label=platform.label(version)))
            bucket.supported = platform.is_supported(version)
        bucket.sessions += 1
        bucket.qc_done += session_id in snapshot.cache
        key = version or "-"
        bucket.versions[key] = bucket.versions.get(key, 0) + 1
    ordered = [per_minor[minor] for minor in sorted(per_minor, key=_minor_key, reverse=True)]
    if group:
        merged: list[Bucket] = []
        for bucket in ordered:
            last = merged[-1] if merged else None
            if (
                last is not None
                and last.label == bucket.label
                and own_minor not in last.minors
                and own_minor not in bucket.minors
            ):
                last.minors.extend(bucket.minors)
                last.sessions += bucket.sessions
                last.qc_done += bucket.qc_done
                last.versions.update(bucket.versions)
            else:
                merged.append(bucket)
        ordered = merged
    if unknown.sessions:
        ordered.append(unknown)
    return ordered


@dataclass(frozen=True)
class Coverage:
    """How far the QC of the sessions found has come: ``done`` of the ``readable`` ones (acquired with a version this
    runner reads) are QC'd; the rest of the ``sessions`` cannot be read by it."""

    sessions: int
    readable: int
    done: int

    @property
    def unreadable(self) -> int:
        return self.sessions - self.readable

    @property
    def share(self) -> float:
        return self.done / self.readable if self.readable else 0.0

    def as_json(self) -> dict[str, Any]:
        return {"sessions": self.sessions, "readable": self.readable, "done": self.done, "unreadable": self.unreadable}


def coverage(platform: Platform, snapshot: Snapshot) -> Coverage:
    """The sessions found, those this runner can read (by their version, as in :func:`version_buckets`) and those of
    them QC'd."""
    sessions = readable = done = 0
    for session_id, version in snapshot.session_versions().items():
        sessions += 1
        if platform.is_supported(version):
            readable += 1
            done += session_id in snapshot.cache
    return Coverage(sessions, readable, done)


@dataclass
class OlderRunner:
    """Sessions whose latest QC was made by another contraqctor version than the running runner's."""

    session_ids: list[str]
    versions: dict[str, int]

    def as_json(self) -> dict[str, Any]:
        return {"sessions": len(self.session_ids), "versions": self.versions}


def _older(cached: str | None, current: Version) -> bool:
    """Whether a cached contraqctor version is older than the running one; an unparsable one counts as older."""
    try:
        return Version(str(cached)) < current
    except InvalidVersion:
        return True


def older_runner(platform: Platform, snapshot: Snapshot, contraqctor_version: str | None) -> OlderRunner:
    """The supported sessions of the table whose cached ``contraqctor_version`` is older than ``contraqctor_version``.

    Newer ones (QC'd before the runner was rolled back) are not flagged: re-running them would not bring them up to
    date."""
    ids: list[str] = []
    versions: dict[str, int] = {}
    try:
        current = Version(contraqctor_version) if contraqctor_version is not None else None
    except InvalidVersion:
        current = None
    if current is None:
        return OlderRunner(ids, versions)
    rows = filter_supported(platform, snapshot.rows)[0]
    for row in sorted(rows, key=_newest_first, reverse=True):
        cached = snapshot.cache.get(row.session_id)
        if cached is None or not _older(cached.contraqctor_version, current):
            continue
        ids.append(row.session_id)
        name = cached.contraqctor_version or "unknown"
        versions[name] = versions.get(name, 0) + 1
    return OlderRunner(ids, versions)


def unsupported_versions(platform: Platform, snapshot: Snapshot) -> dict[str, int]:
    """Session counts of each full version string the platform's pipeline does not support."""
    counts: dict[str, int] = {}
    for version in snapshot.session_versions().values():
        if version is not None and not platform.is_supported(version):
            counts[version] = counts.get(version, 0) + 1
    return counts


def problems_by_rig(snapshot: Snapshot, since: datetime.datetime) -> dict[str, int]:
    """Sessions QC'd since ``since`` with a failed or error result, counted by rig."""
    counts: dict[str, int] = {}
    for row in snapshot.cache.values():
        if row.created is None or row.created < since or not (row.failed or row.error):
            continue
        rig = row.rig_name or "unknown rig"
        counts[rig] = counts.get(rig, 0) + 1
    return dict(sorted(counts.items(), key=lambda item: (-item[1], item[0])))
