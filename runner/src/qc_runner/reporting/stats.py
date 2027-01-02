"""Read cache and discovery data for the Teams digest."""

import datetime
import logging
from dataclasses import dataclass, field
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from qc_runner.discover import SessionRow, _newest_per_session, local_session_path
from qc_runner.platforms import Platform, filter_supported
from qc_runner.runner_errors import RunnerError, flagged, read_runner_errors
from qc_runner.storage import _as_path, read_cache_manifest
from qc_runner.unsupported import read_unsupported, with_unsupported

logger = logging.getLogger(__name__)

CACHE_COLUMNS = ("session_id", "created", "failed", "error", "rig_name")


@dataclass(frozen=True)
class CachedSession:
    """The latest QC of a session in the cache's ``sessions`` table."""

    session_id: str
    created: datetime.datetime | None
    failed: int = 0
    error: int = 0
    rig_name: str | None = None


def _cache_parts(cache_root: Any) -> tuple[Any, dict[str, list[str]]]:
    """The cache folder as a path and the parts of each of its tables (none when there is no cache yet).

    Raises:
        RuntimeError: If the manifest cannot be read.
    """
    root = _as_path(cache_root)
    try:
        manifest = read_cache_manifest(root)
    except Exception as error:
        raise RuntimeError(f"Could not read the cache manifest in {cache_root}: {error}") from error
    return root, manifest["tables"]


def _read_cache_part(root: Any, part: str) -> pa.Table:
    """Read the session fields used by the digest.

    Raises:
        RuntimeError: If the part cannot be read.
    """
    try:
        path = root
        for component in part.split("/"):
            path = path / component
        parquet = pq.ParquetFile(pa.BufferReader(path.read_bytes()))
        return parquet.read(columns=[name for name in CACHE_COLUMNS if name in parquet.schema_arrow.names])
    except Exception as error:
        raise RuntimeError(f"Could not read the cache part {part} in {root}: {error}") from error


def read_cache_sessions(cache_root: Any) -> dict[str, CachedSession]:
    """The latest row (greatest ``created``) of each session in the cache; empty when there is no cache yet.

    Raises:
        RuntimeError: If the manifest or a part listed in it cannot be read.
    """
    root, tables = _cache_parts(cache_root)
    latest: dict[str, CachedSession] = {}
    for part in tables["sessions"]:
        records = _read_cache_part(root, part).to_pylist()
        for record in records:
            session_id = record.get("session_id")
            if not session_id:
                continue
            row = CachedSession(
                session_id=session_id,
                created=record.get("created"),
                failed=record.get("failed") or 0,
                error=record.get("error") or 0,
                rig_name=record.get("rig_name"),
            )
            kept = latest.get(session_id)
            if kept is None or _created(row) > _created(kept):
                latest[session_id] = row
    return latest


def _created(row: CachedSession) -> float:
    return row.created.timestamp() if row.created is not None else float("-inf")


@dataclass
class Snapshot:
    """The sessions found for a platform and its cache."""

    rows: list[SessionRow]
    """The sessions found by the platform's query, with the versions of the unsupported sidecar filled in."""
    cache: dict[str, CachedSession]
    error: str | None = None
    unsupported: dict[str, str] = field(default_factory=dict)
    """The sessions whose inferred version is unsupported (``runner-unsupported.json``), session_id to version."""
    runner_errors: dict[str, RunnerError] = field(default_factory=dict)
    """The sessions with runner errors, their attempts and flag (``runner-errors.json``)."""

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
    try:
        rows = _newest_per_session(platform.read_sessions())
    except Exception as error:
        logger.warning("Could not find the sessions of %s: %s", platform.id, error)
        return Snapshot([], {}, f"Could not find the sessions: {error}")
    try:
        cache = read_cache_sessions(platform.cache)
    except Exception as error:
        logger.warning("Could not read the cache of %s: %s", platform.id, error)
        return Snapshot(rows, {}, f"Could not read the cache: {error}")
    try:
        unsupported = read_unsupported(platform.cache)
    except Exception as error:
        logger.warning("Could not read the unsupported sessions of %s: %s", platform.id, error)
        unsupported = {}
    runner_errors = read_runner_errors(platform.cache)  # an unreadable sidecar is logged and read as empty
    return Snapshot(with_unsupported(rows, unsupported), cache, unsupported=unsupported, runner_errors=runner_errors)


def backlog(platform: Platform, snapshot: Snapshot) -> int:
    """Count pending, supported sessions that can be reached through the platform's mounts."""
    flagged_ids = snapshot.flagged
    pending = [
        row for row in snapshot.rows if row.session_id not in snapshot.cache and row.session_id not in flagged_ids
    ]
    pending, _ = filter_supported(platform, pending)
    if platform.mounts:
        pending = [row for row in pending if local_session_path(row.raw_s3_location, platform.mounts) is not None]
    return len(pending)
