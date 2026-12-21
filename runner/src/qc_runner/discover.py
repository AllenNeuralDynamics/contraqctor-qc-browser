"""Working out which sessions to process: those found for a platform that have no QC in the cache yet.

Sessions are found through the platform's ``query`` hook, called as ``query(platform) -> list[SessionRow]``:
:func:`query_metadata_db` finds them in the AIND metadata database by acquisition type, :func:`read_session_table`
reads a Parquet session table.

Rows that cannot be processed (no ``session_id``, no ``raw_s3_location``, or a location that is not under a
mounted bucket) are dropped with a logged reason; they never stop a pass. A query that fails, a session table or a
cache manifest that cannot be read raises a :class:`RuntimeError`, before anything is written.
"""

import datetime
import logging
import os
import posixpath
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pyarrow as pa
import pyarrow.parquet as pq
from contraqctor.qc.results import read_manifest
from packaging.version import InvalidVersion, Version

if TYPE_CHECKING:
    from qc_runner.platforms import Platform

logger = logging.getLogger(__name__)

METADATA_DB_HOST = "api.allenneuraldynamics.org"
METADATA_DB_COLLECTION = "data_assets"
METADATA_DB_SORT = {"_id": 1}
"""The client pages with ``skip`` (aind-data-access-api 1.10.1 ignores ``paginate_batch_size``); sorting on ``_id``
keeps the pages stable."""
METADATA_DB_PROJECTION = {
    "name": 1,
    "location": 1,
    "acquisition.acquisition_start_time": 1,
    "acquisition.data_streams.code": 1,
}

REQUIRED_COLUMNS = ("session_id", "raw_s3_location", "data_contract_version", "date")
TABLE_VERSION_COLUMN = "version"
"""The version column of a session table given to a platform that has no ``version_column`` of its own (it finds its
sessions in the metadata database): the service's retry tables carry each session's metadata version in it."""


@dataclass(frozen=True)
class SessionRow:
    """A raw session from the session table."""

    session_id: str
    raw_s3_location: str
    asset_name: str
    data_contract_version: str | None
    date: datetime.datetime | None
    version: str | None = None
    """The acquisition version: from the metadata's code entries, or the table's ``version_column``; None when
    unknown."""


def _as_path(location: Any) -> Any:
    """Returns ``location`` as a path: a ``UPath`` for a URL string, a ``Path`` for any other string."""
    if isinstance(location, str):
        if "://" in location:
            from upath import UPath

            return UPath(location)
        return Path(location)
    if isinstance(location, os.PathLike) and not hasattr(location, "read_bytes"):
        return Path(location)
    return location


def known_version(value: Any) -> str | None:
    """``value`` stripped if it is a PEP 440 version, else None (a commit hash or an empty string is unknown)."""
    if value is None or not str(value).strip():
        return None
    text = str(value).strip()
    try:
        Version(text)
    except InvalidVersion:
        return None
    return text


def _cause(error: BaseException) -> str:
    """Returns an exception as ``Type: message`` for error messages."""
    return f"{type(error).__name__}: {error}"


def _query_cause(error: BaseException) -> str:
    """A metadata query's failure without its message, which the database client may build from the request (and so
    from the filter): the exception type, and the HTTP status code when there is one."""
    status = getattr(error, "status_code", None)
    if status is None:
        status = getattr(getattr(error, "response", None), "status_code", None)
    return f"{type(error).__name__}" + (f" (HTTP {status})" if isinstance(status, int) else "")


def _date(value: Any) -> datetime.datetime | None:
    """Returns a session date as a UTC-aware datetime; a naive one is taken as UTC, a ``date`` as midnight UTC, and an
    unparsable one gives None."""
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return datetime.datetime(value.year, value.month, value.day, tzinfo=datetime.UTC)
    if isinstance(value, str):
        try:
            value = datetime.datetime.fromisoformat(value)
        except ValueError:
            return None
    if not isinstance(value, datetime.datetime):
        return None
    if value.tzinfo is None or value.utcoffset() is None:
        return value.replace(tzinfo=datetime.UTC)
    return value.astimezone(datetime.UTC)


# Results go to <output>/<asset name>/, so an asset may not be named after the cache folder or a relative path step.
_RESERVED_ASSET_NAMES = frozenset({"cache", ".", ".."})


def _asset_name(raw_s3_location: str) -> str:
    """Returns the last path component of a location, ignoring a trailing ``/``; empty for a bucket root."""
    scheme, sep, rest = raw_s3_location.rstrip("/").partition("://")
    path = rest if sep else scheme
    return posixpath.basename(path) if "/" in path else ""


def _row(record: dict[str, Any], version_column: str | None = None) -> SessionRow | None:
    """Returns a session row, or None after logging why the record cannot be processed."""
    session_id = record.get("session_id")
    location = record.get("raw_s3_location")
    if not session_id or not str(session_id).strip():
        logger.info("Skipping a session table row with an empty session_id (raw_s3_location %r).", location)
        return None
    if not location or not str(location).strip():
        logger.info("Skipping session %r: its raw_s3_location is empty.", session_id)
        return None
    location = str(location).strip()
    asset_name = _asset_name(location)
    if not asset_name:
        logger.info("Skipping session %r: raw_s3_location %r names no asset.", session_id, location)
        return None
    if asset_name.lower() in _RESERVED_ASSET_NAMES:
        logger.info(
            "Skipping session %r: its asset name %r would clash with the output's own folders.", session_id, asset_name
        )
        return None
    contract_version = record.get("data_contract_version")
    version = record.get(version_column) if version_column else None
    return SessionRow(
        session_id=str(session_id),
        raw_s3_location=location,
        asset_name=asset_name,
        data_contract_version=None if contract_version is None else str(contract_version),
        date=_date(record.get("date")),
        version=known_version(version),
    )


def read_session_table(
    source: "Platform | str", version_column: str | None = None, *, version_required: bool = True
) -> list[SessionRow]:
    """Reads a session table from an ``https://`` or ``s3://`` URL or a local path.

    ``source`` is the URL, or a platform, whose ``session_table`` and ``version_column`` are then used (the
    ``query(platform)`` hook signature). With ``version_column``, that column is read too and kept as each row's
    ``version``; it is required unless ``version_required`` is False (a table without it then has no versions).

    Rows without a ``session_id`` or a ``raw_s3_location`` are dropped, each logged at INFO with its reason and their
    count in one WARNING. Of rows sharing a ``session_id``, only the one with the newest ``date`` is kept.

    Raises:
        RuntimeError: If the table cannot be read or lacks a required column; the message names the URL and the cause.
    """
    if isinstance(source, str | os.PathLike):
        url = str(source)
    else:
        url, version_column = source.session_table, source.version_column
        if not url:
            raise RuntimeError(f"Platform {source.id} has no session_table to read.")
    try:
        data = _as_path(url).read_bytes()
        parquet = pq.ParquetFile(pa.BufferReader(data))
        columns = list(REQUIRED_COLUMNS)
        if version_column and not version_required and version_column not in parquet.schema_arrow.names:
            version_column = None
        if version_column and version_column not in columns:
            columns.append(version_column)
        missing = [name for name in columns if name not in parquet.schema_arrow.names]
        if missing:
            raise ValueError(f"missing column(s) {', '.join(missing)}")
        records = parquet.read(columns=columns).to_pylist()
    except Exception as error:
        raise RuntimeError(f"Could not read the session table {url}: {_cause(error)}") from error
    rows = [row for row in (_row(record, version_column) for record in records) if row is not None]
    dropped = len(records) - len(rows)
    if dropped:
        logger.warning("Dropped %d of %d session table rows that cannot be processed.", dropped, len(records))
    return _newest_per_session(rows)


def _code_version(acquisition: Mapping[str, Any], code_name: str) -> str | None:
    """The ``version`` of the first ``acquisition.data_streams[*].code[*]`` entry named exactly ``code_name`` that is
    a PEP 440 version; entries holding something else (a commit hash) are skipped, so the version may be None."""
    if not code_name:
        return None
    for stream in acquisition.get("data_streams") or []:
        if not isinstance(stream, Mapping):
            continue
        for code in stream.get("code") or []:
            if isinstance(code, Mapping) and code.get("name") == code_name:
                version = known_version(code.get("version"))
                if version is not None:
                    return version
    return None


def _db_row(record: Mapping[str, Any], code_name: str) -> SessionRow | None:
    """Returns a session row for a metadata record, or None after logging which field it lacks."""
    name = record.get("name")
    if not name or not str(name).strip():
        logger.info("Skipping a metadata record with no name (location %r).", record.get("location"))
        return None
    name = str(name).strip()
    location = record.get("location")
    if not location or not str(location).strip():
        logger.info("Skipping session %r: its metadata record has no location.", name)
        return None
    acquisition = record.get("acquisition") or {}
    started = _date(acquisition.get("acquisition_start_time"))
    if started is None:
        logger.info(
            "Skipping session %r: its acquisition.acquisition_start_time is missing or unreadable (%r).",
            name,
            acquisition.get("acquisition_start_time"),
        )
        return None
    if "/" in name or "\\" in name or name.lower() in _RESERVED_ASSET_NAMES:
        logger.info("Skipping session %r: its name cannot be used as a results folder.", name)
        return None
    return SessionRow(
        session_id=name,
        raw_s3_location=str(location).strip(),
        asset_name=name,
        data_contract_version=None,
        date=started,
        version=_code_version(acquisition, code_name),
    )


def metadata_db_client(database: str) -> Any:
    """A client of the AIND metadata database's ``data_assets`` collection in ``database``."""
    from aind_data_access_api.document_db import MetadataDbClient

    return MetadataDbClient(host=METADATA_DB_HOST, database=database, collection=METADATA_DB_COLLECTION)


def query_metadata_db(platform: "Platform", *, client: Any | None = None) -> list[SessionRow]:
    """Finds the platform's raw sessions in the AIND metadata database with its ``query_filter``, passed verbatim.

    The runner adds the projection, the sort and the paging. Each record's ``name`` is the session id and the asset
    name; its ``location`` is the raw S3 location, its ``acquisition.acquisition_start_time`` the date, and the
    ``version`` of the ``acquisition.data_streams[*].code[*]`` entry named ``platform.version_code_name`` the version
    (None when there is none or it is not a PEP 440 version, such as a commit hash: the QC child then infers it from the
    session). Records lacking a name, a location or a start time are skipped, each logged at INFO, their count in one
    WARNING.

    Args:
        platform: The platform; its ``query_filter``, ``metadata_db`` and ``version_code_name`` are used.
        client: A ``MetadataDbClient``-like object; by default one for ``platform.metadata_db``.

    Raises:
        RuntimeError: If the platform has no filter or the query fails; the message names the database and the cause,
            never the filter.
    """
    if not platform.query_filter:
        raise RuntimeError(
            f"Platform {platform.id} has no query_filter to find its sessions by (set QC_RUNNER_QUERY or the "
            "registry's query_filter)."
        )
    try:
        client = client if client is not None else metadata_db_client(platform.metadata_db)
        records = client.retrieve_docdb_records(
            filter_query=dict(platform.query_filter), projection=METADATA_DB_PROJECTION, sort=METADATA_DB_SORT
        )
    except Exception as error:
        raise RuntimeError(
            f"Could not query the metadata database {platform.metadata_db} for the {platform.id} sessions: "
            f"{_query_cause(error)}"
        ) from None
    rows = [row for row in (_db_row(record, platform.version_code_name) for record in records) if row is not None]
    dropped = len(records) - len(rows)
    if dropped:
        logger.warning("Skipped %d of %d metadata records that cannot be processed.", dropped, len(records))
    return _newest_per_session(rows)


def _newest_per_session(rows: list[SessionRow]) -> list[SessionRow]:
    """Keeps, of rows sharing a ``session_id``, the one with the newest ``date`` (a dated row over an undated one)."""
    newest: dict[str, SessionRow] = {}
    for row in rows:
        kept = newest.get(row.session_id)
        if kept is None or _newest_first(row) > _newest_first(kept):
            newest[row.session_id] = row
    if len(newest) < len(rows):
        logger.info("Dropped %d session table rows whose session_id has a newer row.", len(rows) - len(newest))
    return list(newest.values())


def processed_session_ids(cache_root: Any) -> set[str]:
    """Returns the ``session_id`` of every session in the cache's ``sessions`` table.

    Only the parts listed in the manifest's ``tables.sessions`` are read; retired parts are ignored. A cache with no
    manifest (the first run) gives an empty set.

    Raises:
        RuntimeError: If the manifest exists but cannot be read, or a listed part cannot be read.
    """
    root = _as_path(cache_root)
    try:
        manifest = read_manifest(root)
    except Exception as error:
        raise RuntimeError(f"Could not read the cache manifest in {cache_root}: {_cause(error)}") from error
    done: set[str] = set()
    for part in manifest["tables"]["sessions"]:
        try:
            path = root
            for component in part.split("/"):
                path = path / component
            column = pq.read_table(pa.BufferReader(path.read_bytes()), columns=["session_id"])["session_id"]
        except Exception as error:
            raise RuntimeError(f"Could not read the cache part {part} in {cache_root}: {_cause(error)}") from error
        done.update(value for value in column.to_pylist() if value is not None)
    return done


def _newest_first(row: SessionRow) -> tuple[bool, float]:
    return (row.date is not None, row.date.timestamp() if row.date is not None else 0.0)


def pending_sessions(
    table: list[SessionRow],
    done: set[str],
    *,
    retry: Iterable[str] = frozenset(),
    limit: int | None = None,
) -> list[SessionRow]:
    """Returns the sessions to process, newest ``date`` first (undated last).

    A session is pending when it is not in ``done``, or when ``retry`` names it. ``limit`` caps the count.
    """
    retry = set(retry)
    unknown = retry - {row.session_id for row in table}
    if unknown:
        logger.warning("Cannot retry session(s) not in the session table: %s.", ", ".join(sorted(unknown)))
    skip = set(done) - retry
    pending = sorted((row for row in table if row.session_id not in skip), key=_newest_first, reverse=True)
    return pending if limit is None else pending[: max(limit, 0)]


def local_session_path(raw_s3_location: str, mounts: Mapping[str, str]) -> Path | None:
    """Returns the local folder of a raw session through the bucket mounts.

    ``mounts`` maps ``s3://bucket/`` prefixes to local folders. Gives None when no mount holds the location, or the
    location is the mount root itself or climbs out of it.
    """
    location = raw_s3_location.strip().rstrip("/")
    for prefix, folder in mounts.items():
        prefix = prefix.rstrip("/") + "/"
        if not location.startswith(prefix):
            continue
        parts = location[len(prefix) :].split("/")
        if not parts or any(part in ("", ".", "..") for part in parts):
            return None
        return Path(folder).joinpath(*parts)
    return None


def mounted_sessions(rows: Iterable[SessionRow], mounts: Mapping[str, str]) -> list[tuple[SessionRow, Path]]:
    """Pairs each session with its local folder, dropping those not under a mount.

    Each dropped session is logged at INFO with its reason, and their count in one WARNING.
    """
    mounted = []
    total = 0
    for row in rows:
        total += 1
        path = local_session_path(row.raw_s3_location, mounts)
        if path is None:
            logger.info(
                "Skipping session %r: raw_s3_location %r is not under any mount (%s).",
                row.session_id,
                row.raw_s3_location,
                ", ".join(sorted(mounts)) or "none configured",
            )
            continue
        mounted.append((row, path))
    if len(mounted) < total:
        logger.warning("Skipped %d of %d sessions that are not under any mount.", total - len(mounted), total)
    return mounted
