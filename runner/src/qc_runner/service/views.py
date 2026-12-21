"""The words of the pages and of the status API: the verdict sentence, the state, the pace and each run's outcome, in
plain sentence case."""

import datetime
from dataclasses import dataclass

from qc_runner.service.store import (
    FAILED,
    FINISHED,
    MANUAL,
    NIGHTLY,
    RETRY,
    RUNNING,
    SCHEDULED,
    SKIPPED,
    STOPPED,
    Run,
)


@dataclass(frozen=True)
class Part:
    """A piece of a sentence; ``tone`` (``warning``, ``failed``, ``error``) colours it."""

    text: str
    tone: str = ""


class Clock:
    """Formats times in the service's time zone (the local one when ``tz`` is None)."""

    def __init__(self, tz: datetime.tzinfo | None = None):
        self.tz = tz

    def now(self) -> datetime.datetime:
        return datetime.datetime.now(self.tz).astimezone(self.tz)

    def local(self, value: datetime.datetime) -> datetime.datetime:
        return value.astimezone(self.tz)

    def when(self, value: datetime.datetime | None) -> str:
        """``20 Dec 02:00``."""
        if value is None:
            return "-"
        return f"{self.local(value).day} {self.local(value):%b %H:%M}"

    def day(self, value: datetime.datetime | None) -> str:
        """``17 Dec``, with the year when it is not this year."""
        if value is None:
            return "-"
        local = self.local(value)
        text = f"{local.day} {local:%b}"
        return text if local.year == self.now().year else f"{text} {local.year}"

    def time(self, value: datetime.datetime | None) -> str:
        return "-" if value is None else f"{self.local(value):%H:%M}"

    def ago(self, value: datetime.datetime | None) -> str:
        if value is None:
            return "never"
        minutes = int((self.now() - value).total_seconds() // 60)
        if minutes < 1:
            return "just now"
        if minutes < 60:
            return f"{minutes} min ago"
        hours = minutes // 60
        return f"{hours} h ago" if hours < 48 else f"{hours // 24} days ago"

    def date(self, value: datetime.datetime | None) -> str:
        """``2026-12-17``, the local day; ``-`` for None."""
        return "-" if value is None else self.local(value).date().isoformat()

    def short(self, value: datetime.datetime | None) -> str:
        """``14:15`` today, ``17 Dec 14:15`` on another day; ``-`` for None."""
        if value is None:
            return "-"
        local = self.local(value)
        return f"{local:%H:%M}" if local.date() == self.now().date() else f"{local.day} {local:%b %H:%M}"


def plural(count: int, word: str) -> str:
    return f"{count:,} {word}{'' if count == 1 else 's'}"


def _which(run: Run, clock: Clock) -> str:
    if run.trigger == NIGHTLY and clock.now() - run.started < datetime.timedelta(hours=30):
        return "Last night's run"  # a daily pass of an earlier version, in an old state file
    return "The last run"


def verdict(
    backlog: int | None, last: Run | None, progress: dict | None, clock: Clock, stats_error: str | None = None
) -> list[Part]:
    """The answer-first sentence: how many sessions wait, and how the last run went."""
    if progress is not None:
        planned = progress.get("planned")
        done = progress.get("done") or 0
        if planned is None:
            return [Part("A run is going; it is reading the session table.")]
        return [Part(f"A run is going: {done:,} of {plural(planned, 'session')} done.")]
    parts: list[Part] = []
    if backlog is None:
        parts.append(Part("Could not read the sessions." if stats_error else "Reading the sessions."))
    elif backlog == 0:
        parts.append(Part("No session is waiting."))
    else:
        parts.append(Part(f"{plural(backlog, 'session')} waiting."))
    if last is None:
        parts.append(Part(" No run yet."))
        return parts
    which = _which(last, clock)
    if last.status == FINISHED and last.dry_run:
        parts.append(Part(f" {which} was a dry run."))
    elif last.status == FINISHED and last.runner_errors:
        parts.append(Part(f" {which} finished with "))
        parts.append(Part(plural(last.runner_errors, "runner error"), "warning"))
        parts.append(Part("."))
    elif last.status == FINISHED:
        parts.append(Part(f" {which} finished cleanly."))
    elif last.status == SKIPPED:
        parts.append(Part(f" {which} was skipped: previous run still going."))
    elif last.status in (FAILED, STOPPED):
        parts.append(Part(f" {which} "))
        parts.append(Part("could not start or was stopped", "failed"))
        parts.append(Part("."))
    return parts


def state(
    backlog: int | None, last: Run | None, progress: dict | None, paused: bool, stats_error: str | None = None
) -> Part:
    """The headline's one word: paused, failing (the sessions cannot be read, or the last run could not start or was
    stopped), catching up (a run is going or sessions wait), up to date, or reading (the sessions are being read)."""
    if paused:
        return Part("Paused", "warning")
    if stats_error or (progress is None and last is not None and last.status in (FAILED, STOPPED)):
        return Part("Failing", "failed")
    if progress is not None or (backlog is not None and backlog > 0):
        return Part("Catching up", "running")
    if backlog is None:
        return Part("Reading", "muted")
    return Part("Up to date", "ok")


def pace(left: int, done: int, elapsed: datetime.timedelta) -> str | None:
    """``about 19 hours at the current pace`` for ``left`` sessions, from ``done`` sessions in ``elapsed``; None until
    there is a pace to go by (a session done, a minute gone)."""
    seconds = elapsed.total_seconds()
    if left <= 0 or done <= 0 or seconds < 60:
        return None
    remaining = left * seconds / done
    if remaining < 3600:
        minutes = max(round(remaining / 60), 1)
        amount = f"{minutes} minute{'' if minutes == 1 else 's'}"
    elif remaining < 48 * 3600:
        hours = round(remaining / 3600)
        amount = f"{hours} hour{'' if hours == 1 else 's'}"
    else:
        amount = f"{round(remaining / 86400)} days"
    return f"about {amount} at the current pace"


def duration(seconds: float | None) -> str:
    """``6m12s``, ``1h05m09s`` past an hour; ``-`` for None."""
    if seconds is None:
        return "-"
    total = max(int(seconds), 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}h{minutes:02d}m{secs:02d}s" if hours else f"{minutes}m{secs:02d}s"


def megabytes(value: int | None) -> str:
    """``610 MB``, ``1.4 GB`` from 1,024 MB on (the log gives MiB); ``-`` for None."""
    if value is None:
        return "-"
    return f"{value:,} MB" if value < 1024 else f"{value / 1024:.1f} GB"


def plain(parts: list[Part]) -> str:
    return "".join(part.text for part in parts)


TRIGGERS = {SCHEDULED: "scheduled", NIGHTLY: "nightly", MANUAL: "manual", RETRY: "retry"}


@dataclass(frozen=True)
class Outcome:
    """How a run went, for its row: a short ``pill`` (``tone`` ``run``, ``fail`` or none) and a one-line ``summary``
    whose ``parts`` may be coloured."""

    pill: str
    tone: str
    parts: list[Part]


def outcome(run: Run) -> Outcome:
    """The pill and the one-line summary of a run."""
    if run.status == RUNNING:
        done = f"{run.done:,} of {run.planned:,} done" if run.planned is not None else f"{run.done:,} done so far"
        return Outcome("running", "run", [Part(done)])
    if run.status == SKIPPED:
        return Outcome("skipped", "", [Part(run.note or "Skipped")])
    if run.status == FAILED:
        code = f" (exit {run.exit_code})" if run.exit_code is not None else ""
        repeated = f", {run.attempts} times in a row" if run.attempts > 1 else ""
        return Outcome("failed", "fail", [Part(run.note or f"Could not run{code}{repeated}")])
    if run.status == STOPPED:
        return Outcome("stopped", "fail", [Part(run.note or "Stopped")])
    if run.dry_run:
        pending = f": {plural(run.pending, 'session')} pending" if run.pending is not None else ""
        return Outcome("dry run", "", [Part(f"Dry run{pending}, nothing processed")])
    parts = [Part(f"{run.sessions_processed:,} done")]
    if run.problems:
        parts += [Part(" · "), Part(f"{run.problems:,} failed QC", "s-failed")]
    if run.runner_errors:
        parts += [Part(" · "), Part(plural(run.runner_errors, "runner error"), "s-error")]
    return Outcome("ok", "", parts)
