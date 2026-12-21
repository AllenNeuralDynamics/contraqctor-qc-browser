"""The daily report: at most once a day, one Teams message with everything worth telling, sent only when there are
new problems.

At or after the report time (``QC_RUNNER_REPORT_TIME``, whose zone is the service's "local day") the
:class:`Reporter` evaluates the period since the last report that was sent: it builds the report from the cache and
the last discovery, and sends it if the period has at least one newly failed session or one newly flagged session
(flagged after repeated runner errors), the platform has a webhook and its Teams notifications are on (they are off
by default: see :class:`Reporter`). Otherwise the day is stored as evaluated (``"no new problems"`` or
``"notifications off"``) and nothing is sent; its problems-free period is then part of the next sent report. Missing
sessions, the backlog, new versions and a pause are in the card when it is sent, but never cause a send on their own.
The figures are stored with the time the report was sent, so a restart never evaluates or sends a day twice. A report
missed while the service was down is evaluated when it starts the same day; past days never are. A failed send is
logged (without the webhook URL) and tried once more an hour later at the earliest.
"""

import dataclasses
import datetime
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from packaging.version import InvalidVersion, Version

from qc_runner.platforms import Platform
from qc_runner.service.events import Events, SendResult
from qc_runner.service.notify import Message
from qc_runner.service.pins import Pins
from qc_runner.service.stats import Snapshot, Snapshots, backlog, problems_by_rig
from qc_runner.service.store import Store

logger = logging.getLogger(__name__)

UTC = datetime.UTC
REPORT_EVENT = "daily report"
MISSING_AFTER = datetime.timedelta(hours=24)
"""A discovered session acquired longer ago than this with no QC is reported missing."""
RETRY_AFTER = datetime.timedelta(hours=1)
"""How long after a failed send the report is tried again (once)."""
MAX_ATTEMPTS = 2
VIEWER_IDS = 20
"""Most failing sessions put in the viewer link as ``session`` filters; with more, the link gives the date range."""
REASON_WINDOW = datetime.timedelta(days=14)
"""How far back the runs are searched for why a missing session failed."""
VERSIONS_BASELINE = "versions.baseline"
"""Setting set once the versions first seen were recorded as known (only later ones are new)."""
NO_NEW_PROBLEMS = "no new problems"
"""Why a day's report was evaluated and not sent."""
NOTIFICATIONS_OFF = "notifications off"
"""Why a day's report was evaluated and not sent: the Teams notifications are off (the default)."""

IN_QUEUE, WAITING, PAUSED, TIMED_OUT = "in the queue", "waiting", "paused", "timed out"
"""Why a missing session has no QC when no run failed on it: queued for a re-run (``IN_QUEUE``), waiting for a pass
like any pending session (``WAITING``), or the runs are paused."""


def _time(value: datetime.datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse(value: str | None) -> datetime.datetime | None:
    return datetime.datetime.fromisoformat(value) if value else None


@dataclass
class Missing:
    """A session found by discovery more than a day ago that has no QC, and why."""

    session_id: str
    acquired: datetime.datetime
    reason: str
    """``"runner error: <text>"``, ``"timed out"``, ``"in the queue"`` (queued for a re-run), ``"waiting"`` or
    ``"paused"``. Reports stored before ``"waiting"`` existed say ``"in the queue"`` for waiting sessions."""

    def as_json(self) -> dict[str, Any]:
        return {"session_id": self.session_id, "acquired": _time(self.acquired), "reason": self.reason}

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "Missing":
        return cls(data["session_id"], _parse(data["acquired"]), data["reason"])


@dataclass
class DailyReport:
    platform: str
    day: datetime.date
    generated: datetime.datetime
    qc_since_previous: int
    failed_by_rig: dict[str, int]
    failed_ids: list[str]
    """Sessions QC'd since the previous report with a failed or error result, newest first."""
    runner_error_ids: list[str]
    """Sessions the runs since the previous report could not process (and not QC'd since)."""
    missing: list[Missing]
    backlog: int
    backlog_change: int | None
    """Change of the backlog since the previous report; None without one."""
    new_versions: dict[str, bool]
    """Acquisition versions seen for the first time: version to whether the runner reads it."""
    pins: dict[str, str]
    paused_since: datetime.datetime | None
    discovery_as_of: datetime.datetime
    since: datetime.datetime | None = None
    """The start of the period reported: the last sent report's time, else a day before ``generated``."""
    platform_name: str = ""
    flagged_ids: list[str] = field(default_factory=list)
    """Every session flagged after too many runner errors (never retried automatically) when the report was made."""
    newly_flagged_ids: list[str] | None = None
    """The flagged sessions whose last failure is in the period (at or after ``since``): only these can be new. None
    (a report stored before it was kept) counts every flagged session."""

    def as_json(self) -> dict[str, Any]:
        return {
            "platform": self.platform,
            "platform_name": self.platform_name,
            "day": self.day.isoformat(),
            "generated": _time(self.generated),
            "since": _time(self.since),
            "qc_since_previous": self.qc_since_previous,
            "failed_by_rig": dict(self.failed_by_rig),
            "failed_ids": list(self.failed_ids),
            "runner_error_ids": list(self.runner_error_ids),
            "flagged_ids": list(self.flagged_ids),
            "newly_flagged_ids": list(self.newly_flagged_ids) if self.newly_flagged_ids is not None else None,
            "missing": [item.as_json() for item in self.missing],
            "backlog": self.backlog,
            "backlog_change": self.backlog_change,
            "new_versions": dict(self.new_versions),
            "pins": dict(self.pins),
            "paused_since": _time(self.paused_since),
            "discovery_as_of": _time(self.discovery_as_of),
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "DailyReport":
        return cls(
            platform=data["platform"],
            platform_name=data.get("platform_name", ""),
            day=datetime.date.fromisoformat(data["day"]),
            generated=_parse(data["generated"]),
            since=_parse(data.get("since")),
            qc_since_previous=data["qc_since_previous"],
            failed_by_rig=dict(data["failed_by_rig"]),
            failed_ids=list(data["failed_ids"]),
            runner_error_ids=list(data["runner_error_ids"]),
            flagged_ids=list(data.get("flagged_ids", [])),
            newly_flagged_ids=list(data["newly_flagged_ids"]) if data.get("newly_flagged_ids") is not None else None,
            missing=[Missing.from_json(item) for item in data["missing"]],
            backlog=data["backlog"],
            backlog_change=data["backlog_change"],
            new_versions=dict(data["new_versions"]),
            pins=dict(data["pins"]),
            paused_since=_parse(data["paused_since"]),
            discovery_as_of=_parse(data["discovery_as_of"]),
        )


def _aware(value: datetime.datetime) -> datetime.datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _version_key(version: str) -> tuple[int, Any]:
    try:
        return (1, Version(version))
    except InvalidVersion:
        return (0, version)


def known_versions(snapshot: Snapshot) -> set[str]:
    """Every acquisition version of the snapshot's sessions."""
    return {version for version in snapshot.session_versions().values() if version}


def failure_reasons(store: Store, platform_id: str, since: datetime.datetime) -> dict[str, str]:
    """The latest failure reason of each session the runs ended since ``since`` could not process."""
    reasons: dict[str, str] = {}
    for run in store.runs_ended_since(platform_id, since):  # oldest first: a later reason replaces an earlier one
        reasons.update(run.failure_reasons or dict.fromkeys(run.failing_ids, "runner error"))
    return reasons


def missing_sessions(platform: Platform, snapshot: Snapshot, store: Store, now: datetime.datetime) -> list[Missing]:
    """The sessions found that were acquired more than :data:`MISSING_AFTER` before ``now``, that this runner can read
    and that have no QC, newest first, each with why: its last failure in the runs of the last
    :data:`REASON_WINDOW`, else its runner error on record (``runner error: <text>``, whether it is still in its
    back-off or flagged: either way the runner failed on it), else paused, queued for a re-run, or waiting."""
    paused_since = store.paused(platform.id)
    queued = store.queued(platform.id)
    reasons = failure_reasons(store, platform.id, now - REASON_WINDOW)
    cutoff = now - MISSING_AFTER
    missing: dict[str, Missing] = {}
    for row in snapshot.rows:
        if (
            row.date is None
            or _aware(row.date) >= cutoff
            or row.session_id in snapshot.cache
            or row.session_id in snapshot.unsupported
            or (row.version is not None and not platform.is_supported(row.version))
            or row.session_id in missing
        ):
            continue
        reason = reasons.get(row.session_id)
        if reason is None and (entry := snapshot.runner_errors.get(row.session_id)) is not None:
            # In its back-off or flagged: labelled with its runner error either way (it is missing because of it).
            reason = f"runner error: {entry.reason}" if entry.reason else "runner error"
        if reason is None:
            reason = PAUSED if paused_since is not None else IN_QUEUE if row.session_id in queued else WAITING
        missing[row.session_id] = Missing(row.session_id, _aware(row.date), reason)
    return sorted(missing.values(), key=lambda item: (-item.acquired.timestamp(), item.session_id))


def build_report(
    platform: Platform,
    snapshot: Snapshot,
    store: Store,
    *,
    now: datetime.datetime,
    previous: DailyReport | None,
    pins: Pins | None = None,
    not_before: datetime.datetime | None = None,
) -> DailyReport:
    """The report of ``platform`` at ``now`` (an aware time in the service's zone, whose date is the report's day).

    The period reported starts at the ``previous`` report, the last one sent (a day before ``now`` without one), or at
    ``not_before`` (when the notifications were turned on) if that is later.
    """
    since = previous.generated if previous is not None else now - MISSING_AFTER
    if not_before is not None and _aware(not_before) > since:
        since = _aware(not_before).astimezone(now.tzinfo)
    recent = [
        cached
        for cached in snapshot.cache.values()
        if cached.created is not None and since <= _aware(cached.created) <= now
    ]
    recent.sort(key=lambda cached: (_aware(cached.created), cached.session_id), reverse=True)
    failed = [cached.session_id for cached in recent if cached.failed or cached.error]

    runner_errors: dict[str, None] = {}
    for run in store.runs_ended_since(platform.id, since):
        reasons = run.failure_reasons or dict.fromkeys(run.failing_ids, "runner error")
        for session_id, reason in reasons.items():
            cached = snapshot.cache.get(session_id)
            done_since = cached is not None and cached.created is not None and _aware(cached.created) > run.ended
            # One still in its back-off is retried before it is told; a flagged one is told as flagged.
            if reason.startswith("runner error") and not done_since and session_id not in snapshot.runner_errors:
                runner_errors[session_id] = None
    flagged_ids = sorted(snapshot.flagged)
    # A session flagged before the period (before the notifications were turned on, say) is listed, but is not new.
    newly_flagged = [
        session_id
        for session_id in flagged_ids
        if (last := snapshot.flagged[session_id].last) is not None and _aware(last) >= since
    ]

    paused_since = store.paused(platform.id)
    missing = missing_sessions(platform, snapshot, store, now)

    waiting = len(backlog(platform, snapshot, queued=store.queued(platform.id)))
    if store.setting(platform.id, VERSIONS_BASELINE) == "1":
        new = sorted(known_versions(snapshot) - store.notified_versions(platform.id), key=_version_key)
        new_versions = {version: platform.is_supported(version) for version in new}
    else:
        new_versions = {}

    return DailyReport(
        platform=platform.id,
        platform_name=platform.name,
        day=now.date(),
        generated=now,
        since=since,
        qc_since_previous=len(recent),
        failed_by_rig=problems_by_rig(dataclasses.replace(snapshot, cache={c.session_id: c for c in recent}), since),
        failed_ids=failed,
        runner_error_ids=list(runner_errors),
        flagged_ids=flagged_ids,
        newly_flagged_ids=newly_flagged,
        missing=missing,
        backlog=waiting,
        backlog_change=waiting - previous.backlog if previous is not None else None,
        new_versions=new_versions,
        pins={name: str(value) for name, value in (pins.as_json() if pins else {}).items() if value},
        paused_since=paused_since,
        discovery_as_of=snapshot.loaded,
    )


def new_problems(report: DailyReport, previous: DailyReport | None) -> list[str]:
    """The sessions that make the report worth sending: those that failed QC in its period, or were flagged after too
    many runner errors in its period (their last failure at or after its ``since``), that the ``previous`` (last sent)
    report did not already list as such. A session that keeps failing, or stays flagged, is in every card that is sent
    but never causes a send on its own. One still in its
    runner-error back-off never causes a send either: it is not among the runner errors or the flagged sessions of
    the card, but once it is over a day old it is among the missing sessions, labelled with its runner error
    (``runner error: <text>``, see :func:`missing_sessions`)."""
    told_failed = set(previous.failed_ids) if previous is not None else set()
    told_flagged = set(previous.flagged_ids) if previous is not None else set()
    fresh = [session_id for session_id in report.failed_ids if session_id not in told_failed]
    flagged = report.newly_flagged_ids if report.newly_flagged_ids is not None else report.flagged_ids
    fresh += [session_id for session_id in flagged if session_id not in told_flagged]
    return list(dict.fromkeys(fresh))


def has_new_problems(report: DailyReport, previous: DailyReport | None = None) -> bool:
    """Whether the report has a new problem (:func:`new_problems`)."""
    return bool(new_problems(report, previous))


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
        start = (report.since or report.generated - MISSING_AFTER).astimezone(report.generated.tzinfo)
        pairs += [("from", start.date().isoformat()), ("to", report.day.isoformat())]
        if report.failed_ids:
            pairs.append(("failing", "1"))
    query = urlencode(pairs, quote_via=lambda text, *args: quote(text, safe=""))
    return f"{viewer_url}{'&' if '?' in viewer_url else '?'}{query}"


def _plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def report_message(report: DailyReport, link: str | None, viewer_link: str | None) -> Message:
    """The Teams card of a report."""
    zone = report.generated.tzinfo

    def when(value: datetime.datetime | None) -> str:
        return value.astimezone(zone).strftime("%a %d %b %H:%M") if value is not None else "-"

    name = report.platform_name or report.platform
    lines = []
    if report.paused_since is not None:
        lines.append(f"Paused since {when(report.paused_since)}: no run starts until it is resumed.")
    failed = len(report.failed_ids)
    lines.append(
        f"{_plural(report.qc_since_previous, 'session')} QC'd since {when(report.since)}"
        + (f", {failed:,} with failed checks or errors." if failed else ", none with failed checks or errors.")
    )
    if report.runner_error_ids:
        lines.append(
            f"{_plural(len(report.runner_error_ids), 'session')} could not be processed (runner errors); "
            "Retry failed on the status page runs them again."
        )
    if report.flagged_ids:
        lines.append(
            f"{_plural(len(report.flagged_ids), 'session')} flagged after repeated runner errors: never retried "
            "automatically; Retry on the status page runs them again."
        )
    stuck = [item for item in report.missing if item.reason not in (IN_QUEUE, WAITING, PAUSED)]
    if report.missing:
        counts: dict[str, int] = {}
        for item in report.missing:
            kind = "runner error" if item.reason.startswith("runner error") else item.reason
            counts[kind] = counts.get(kind, 0) + 1
        detail = ", ".join(f"{count:,} {kind}" for kind, count in sorted(counts.items()))
        lines.append(f"{_plural(len(report.missing), 'session')} acquired over 24 h ago have no QC ({detail}).")
    if report.new_versions:
        listed = ", ".join(
            f"{version} ({'read by this runner' if supported else 'not read by this runner'})"
            for version, supported in report.new_versions.items()
        )
        lines.append(f"New acquisition versions: {listed}.")
    lines.append(f"Sessions as found at {when(report.discovery_as_of)}.")

    facts = {"QC'd": f"{report.qc_since_previous:,}", "Failed checks or errors": f"{failed:,}"}
    facts.update({f"Failed on {rig}": f"{count:,}" for rig, count in report.failed_by_rig.items()})
    facts["Runner errors"] = f"{len(report.runner_error_ids):,}"
    facts["Flagged"] = f"{len(report.flagged_ids):,}"
    facts["Missing after 24 h"] = f"{len(report.missing):,}"
    change = f" ({report.backlog_change:+,} since the last report)" if report.backlog_change is not None else ""
    facts["Backlog"] = f"{report.backlog:,}{change}"
    pins = report.pins
    if pins.get("pipeline_package") or pins.get("pipeline_version"):
        facts["Pipeline"] = " ".join(filter(None, [pins.get("pipeline_package"), pins.get("pipeline_version")]))
    if pins.get("contraqctor_version"):
        facts["contraqctor"] = pins["contraqctor_version"]
    if pins.get("contract_name"):
        facts["Contract"] = " ".join(filter(None, [pins.get("contract_name"), pins.get("contract_version")]))
    if pins.get("runner_commit"):
        facts["Runner"] = pins["runner_commit"]

    links = []
    if link:
        links.append(("Open the status page", link))
    if viewer_link:
        links.append(("Open the failing sessions in the viewer" if failed else "Open the viewer", viewer_link))
    if report.runner_error_ids or report.flagged_ids or stuck:
        tone = "attention"
    elif failed or report.paused_since is not None or not all(report.new_versions.values()):
        tone = "warning"
    else:
        tone = "good"
    return Message(
        f"{name}: daily QC report, {report.day:%a %d %b %Y}",
        lines,
        facts=facts,
        id_groups={
            "Failed checks or errors": report.failed_ids,
            "Runner errors": report.runner_error_ids,
            "Flagged (repeated runner errors)": report.flagged_ids,
            "Missing (runner error or timed out)": [item.session_id for item in stuck],
        },
        links=links,
        tone=tone,
    )


def _report_time(value: str) -> datetime.time:
    hours, minutes = (int(part) for part in value.split(":"))
    return datetime.time(hours, minutes)


@dataclass
class Reporter:
    """Evaluates each platform's daily report once a day, at or after ``report_time`` (HH:MM in ``tz``, local by
    default), and sends it when it has new problems (:func:`has_new_problems`).

    The scheduler calls :meth:`tick`. A platform with no webhook gets its report's figures stored, nothing sent; so
    does one whose Teams notifications are off (the default; the day is then stored as evaluated, ``"notifications
    off"``). Once they are turned on, the period reported starts no earlier than that.
    """

    store: Store
    platforms: dict[str, Platform]
    events: Events
    snapshots: Snapshots
    report_time: str = "08:00"
    tz: datetime.tzinfo | None = None
    pins: Callable[[Platform], Pins] = field(default=lambda platform: Pins())
    link: Callable[[str], str | None] = field(default=lambda platform_id: None)
    viewer_url: Callable[[Platform], str | None] = field(default=lambda platform: platform.viewer_url)

    def local(self, at: datetime.datetime) -> datetime.datetime:
        return at.astimezone(self.tz) if self.tz is not None else at.astimezone()

    def build(self, platform_id: str, at: datetime.datetime, snapshot: Snapshot | None = None) -> DailyReport | None:
        """The report of a platform at ``at`` (from ``snapshot``, else a fresh one), or None when its sessions could
        never be read."""
        platform = self.platforms[platform_id]
        if snapshot is None:
            snapshot = self.snapshots.load(platform_id)
        if snapshot is None or snapshot.error is not None:
            snapshot = self.snapshots.last_good(platform_id)
        if snapshot is None:
            return None
        local = self.local(at)
        previous = self.last_sent(platform_id, local.date())
        return build_report(
            platform,
            snapshot,
            self.store,
            now=local,
            previous=previous,
            pins=self.pins(platform),
            not_before=self.store.notifications_since(platform_id),
        )

    def last_sent(self, platform_id: str, before: datetime.date) -> DailyReport | None:
        """The last report sent before the day ``before``: the period starts there, so the days evaluated with no new
        problems are folded into it. When none was sent within ``REPORTS_KEPT`` (90 days, the reports kept), or ever,
        there is none: the period is then the last day (:data:`MISSING_AFTER`), and every problem in it is new."""
        stored = self.store.previous_report(platform_id, before, sent=True)
        return DailyReport.from_json(stored.report) if stored is not None and stored.report else None

    def message(self, report: DailyReport) -> Message:
        platform = self.platforms[report.platform]
        return report_message(report, self.link(platform.id), viewer_link(platform, report, self.viewer_url(platform)))

    def tick(self, at: datetime.datetime) -> list[str]:
        """Evaluates the reports due at ``at`` and sends those with new problems; returns the platforms whose report was
        sent."""
        sent = []
        for platform_id in self.platforms:
            try:
                if self._tick(platform_id, at):
                    sent.append(platform_id)
            except Exception:
                logger.exception("Could not make the daily report of %s.", platform_id)
        return sent

    def _tick(self, platform_id: str, at: datetime.datetime) -> bool:
        local = self.local(at)
        today = local.date()
        if local.time() < _report_time(self.report_time):
            return False
        stored = self.store.report(platform_id, today)
        if stored is not None and (stored.sent_at is not None or stored.skipped is not None):
            return False  # sent, or evaluated with nothing new: a day is never evaluated twice
        if not self.events.notifier(platform_id).configured:
            if stored is None or stored.report is None:  # keep the day's figures for the next report's changes
                report = self.build(platform_id, at)
                if report is not None:
                    self.store.save_report(platform_id, today, json.dumps(report.as_json()))
            return False
        if self.store.notifications_since(platform_id) is None:
            # Off: the day is evaluated (its figures kept for the next report's changes) and nothing is sent.
            report = self.build(platform_id, at)
            if report is not None:
                self.store.save_report(platform_id, today, json.dumps(report.as_json()), skipped=NOTIFICATIONS_OFF)
            return False
        if stored is not None and (
            stored.attempts >= MAX_ATTEMPTS
            or (stored.attempts and stored.last_attempt is not None and at - stored.last_attempt < RETRY_AFTER)
        ):
            return False
        report = self.build(platform_id, at)
        if report is None:
            error = "The sessions could not be read."
            logger.warning("Could not make the daily report of %s: %s", platform_id, error)
            self.store.save_report(platform_id, today, None, attempt_at=at, error=error)
            return False
        if not has_new_problems(report, self.last_sent(platform_id, today)):
            logger.info(
                "No daily report for %s today: no failed or flagged session that the last report did not list.",
                platform_id,
            )
            self.store.save_report(platform_id, today, json.dumps(report.as_json()), skipped=NO_NEW_PROBLEMS)
            return False
        result = self.events.send(platform_id, self.message(report), REPORT_EVENT)
        # A crash between a successful send and this save sends the day's report again at the next start.
        self.store.save_report(
            platform_id,
            today,
            json.dumps(report.as_json()),
            at if result.sent else None,
            attempt_at=at,
            error=None if result.sent else (result.error or "Could not send."),
        )
        if result.sent:
            self.store.add_notified_versions(platform_id, report.new_versions)
        return result.sent

    def send_test(self, platform_id: str, at: datetime.datetime) -> SendResult | None:
        """Sends today's report as a test, whether or not it has new problems, without marking the day as sent; None
        when it cannot be made."""
        report = self.build(platform_id, at)
        if report is None:
            return None
        message = self.message(report)
        message.title = f"Test: {message.title}"
        message.lines.insert(
            0,
            f"A test of the daily report; the real one is sent at {self.report_time} on the days with a newly failed "
            "or flagged session.",
        )
        return self.events.send(platform_id, message, "test")
