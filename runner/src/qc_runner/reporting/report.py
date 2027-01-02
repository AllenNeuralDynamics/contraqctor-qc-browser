"""Summarize discovery and cache results for one pipeline."""

import datetime
from collections import Counter
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from packaging.version import InvalidVersion, Version

from qc_runner.platforms import Platform
from qc_runner.reporting.stats import Snapshot, backlog

MISSING_AFTER = datetime.timedelta(hours=24)
VIEWER_IDS = 20


@dataclass
class DailyReport:
    platform: str
    day: datetime.date
    generated: datetime.datetime
    since: datetime.datetime
    qc_since_previous: int
    failed_ids: list[str]
    runner_error_ids: list[str]
    flagged_ids: list[str]
    newly_flagged_ids: list[str]
    missing: int
    backlog: int
    new_versions: dict[str, bool]
    discovered: int
    qc_done: int
    unsupported: int
    unsupported_versions: dict[str, int]
    failed_by_rig: dict[str, int]
    missing_sessions: list[dict[str, Any]]
    open_runner_errors: int

    def as_json(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "day": self.day.isoformat(),
            "generated": self.generated.isoformat(),
            "since": self.since.isoformat(),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DailyReport":
        return cls(
            **{
                **data,
                "day": datetime.date.fromisoformat(data["day"]),
                "generated": datetime.datetime.fromisoformat(data["generated"]),
                "since": datetime.datetime.fromisoformat(data["since"]),
            }
        )


def _aware(value: datetime.datetime) -> datetime.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=datetime.UTC)


def _version_key(version: str) -> tuple[int, Any]:
    try:
        return (1, Version(version))
    except InvalidVersion:
        return (0, version)


def known_versions(snapshot: Snapshot) -> set[str]:
    """Every acquisition version of the snapshot's sessions."""
    return {version for version in snapshot.session_versions().values() if version}


def build_report(
    platform: Platform,
    snapshot: Snapshot,
    *,
    now: datetime.datetime,
    previous: DailyReport | None,
    notified_versions: set[str] | None,
) -> DailyReport:
    since = previous.generated if previous is not None else now - MISSING_AFTER
    recent = sorted(
        (
            cached
            for cached in snapshot.cache.values()
            if cached.created is not None and since <= _aware(cached.created) <= now
        ),
        key=lambda cached: (_aware(cached.created), cached.session_id),
        reverse=True,
    )
    flagged = snapshot.flagged
    missing = [
        row
        for row in snapshot.rows
        if row.date is not None
        and _aware(row.date) < now - MISSING_AFTER
        and row.session_id not in snapshot.cache
        and row.session_id not in snapshot.unsupported
        and (row.version is None or platform.is_supported(row.version))
    ]
    unsupported = Counter(
        (row.version or "unknown")
        for row in snapshot.rows
        if row.session_id in snapshot.unsupported or not platform.is_supported(row.version)
    )
    failed = [cached for cached in recent if cached.failed or cached.error]
    new = known_versions(snapshot) - notified_versions if notified_versions is not None else set()
    return DailyReport(
        platform=platform.id,
        day=now.date(),
        generated=now,
        since=since,
        qc_since_previous=len(recent),
        failed_ids=[cached.session_id for cached in failed],
        runner_error_ids=sorted(
            session_id
            for session_id, error in snapshot.runner_errors.items()
            if session_id not in snapshot.cache
            and session_id not in flagged
            and error.last is not None
            and since <= _aware(error.last) <= now
        ),
        flagged_ids=sorted(flagged),
        newly_flagged_ids=sorted(
            session_id
            for session_id, error in flagged.items()
            if error.last is not None and since <= _aware(error.last) <= now
        ),
        missing=len(missing),
        backlog=backlog(platform, snapshot),
        new_versions={version: platform.is_supported(version) for version in sorted(new, key=_version_key)},
        discovered=len(snapshot.rows),
        qc_done=sum(row.session_id in snapshot.cache for row in snapshot.rows),
        unsupported=unsupported.total(),
        unsupported_versions=dict(unsupported),
        failed_by_rig=dict(Counter(cached.rig_name or "unknown" for cached in failed)),
        missing_sessions=[
            {
                "session_id": row.session_id,
                "acquired": _aware(row.date).isoformat(),
                "raw_data": row.raw_s3_location,
                "version": row.version,
                "runner_error": snapshot.runner_errors[row.session_id].reason
                if row.session_id in snapshot.runner_errors
                else None,
            }
            for row in missing[:500]
        ],
        open_runner_errors=sum(session_id not in snapshot.cache for session_id in snapshot.runner_errors),
    )


def has_new_problems(report: DailyReport, previous: DailyReport | None) -> bool:
    told_failed = set(previous.failed_ids) if previous else set()
    told_flagged = set(previous.flagged_ids) if previous else set()
    return bool(set(report.failed_ids) - told_failed or set(report.newly_flagged_ids) - told_flagged)


def data_root(output: str) -> str | None:
    """The viewer's ``root`` for a platform output: its http(s) address (an ``s3://`` one through the bucket's
    public endpoint), or None for a local folder."""
    parts = urlsplit(output)
    if parts.scheme == "s3" and parts.netloc:
        key = parts.path.strip("/")
        return f"https://{parts.netloc}.s3.amazonaws.com/{key}/" if key else f"https://{parts.netloc}.s3.amazonaws.com/"
    if parts.scheme in ("http", "https") and parts.netloc:
        return output.rstrip("/") + "/"
    return None


def viewer_link(platform: Platform, report: DailyReport, viewer_url: str | None) -> str | None:
    """The viewer showing the report's failing sessions: one ``session`` filter each when there are at most
    ``VIEWER_IDS``, else the report's days (failing rows only). Its ``root`` is the platform's output."""
    if not viewer_url:
        return None
    pairs: list[tuple[str, str]] = []
    root = data_root(platform.output)
    if root is not None:
        pairs.append(("root", root))
    if 0 < len(report.failed_ids) <= VIEWER_IDS:
        pairs += [("session", session_id) for session_id in report.failed_ids]
    else:
        start = report.since.astimezone(report.generated.tzinfo)
        pairs += [("from", start.date().isoformat()), ("to", report.day.isoformat())]
        if report.failed_ids:
            pairs.append(("failing", "1"))
    query = urlencode(pairs, quote_via=lambda text, *args: quote(text, safe=""))
    return f"{viewer_url}{'&' if '?' in viewer_url else '?'}{query}"
