"""Starting runs: each run is a ``qc-runner run`` subprocess, so the web process stays responsive and a crash of the
pass cannot take it down. Its output is parsed for progress and saved as the run's log.

The :class:`Scheduler` starts a pass every ``QC_RUNNER_INTERVAL_MINUTES`` (counted from the start of the last one)
when none is going and the platform is not paused. A scheduled pass that cannot start because one is going (here, or
in another process holding the S3 run lock) records nothing; one that found nothing pending is dropped from the run
history once it ends (the status page still says when the sessions were last checked). A manual run is not started
while the S3 run lock is held by a live pass (its heartbeat newer than ``LOCK_STALE_AFTER``): it is recorded as skipped
instead. Nothing is sent about a run: its outcome reaches Teams in the next daily report (:mod:`.report`). A paused
platform starts no run.
"""

import collections
import datetime
import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import psutil
import pyarrow as pa
import pyarrow.parquet as pq

from qc_runner.discover import REQUIRED_COLUMNS, TABLE_VERSION_COLUMN
from qc_runner.lock import LOCK_FILE, store_for
from qc_runner.platforms import Platform
from qc_runner.runner_errors import held_back, read_runner_errors
from qc_runner.service.stats import Snapshots
from qc_runner.service.store import (
    FAILED,
    FINISHED,
    RETRY,
    RUNNING,
    RUNS_KEPT,
    SCHEDULED,
    SKIPPED,
    Run,
    Store,
    now,
)

logger = logging.getLogger(__name__)

LOCK_STALE_AFTER = datetime.timedelta(hours=6)
"""The default ``--lock-stale-after`` of ``qc-runner run``."""
TAIL_LINES = 400
"""Lines of a run's output kept as its log tail."""
PROGRESS_EVERY = 2.0
"""Seconds between progress writes to the state file while a run goes."""
SKIPPED_NOTE = "Skipped: previous run still going"
REASON_CHARS = 200
"""Most characters of a runner error's text kept as the session's failure reason."""
TERM_GRACE = 15.0
"""Seconds a run is given to stop after SIGTERM (it kills its sessions and releases the lock) before it is killed."""
STOP_JOIN = 10.0
"""Seconds :meth:`RunManager.stop_all` waits for a stopped run's thread to record its end."""
LAST_STARTED = "pass.last_started"
"""Setting: when the last pass of the platform started (scheduled passes are counted from it)."""
LAST_CHECKED = "pass.last_checked"
"""Setting: when the last pass that ran to its end ended (the status page's "last checked")."""


class Busy(RuntimeError):
    """A run of this platform is already going."""


class NothingToRetry(RuntimeError):
    """The last run left no session to retry."""


class Paused(RuntimeError):
    """The platform is paused: no run starts until it is resumed."""


def lock_holder(platform: Platform, stale_after: datetime.timedelta = LOCK_STALE_AFTER) -> dict[str, Any] | None:
    """The content of the platform's run lock if a live pass holds it, else None.

    Raises:
        Exception: Whatever reading the lock raises (for example S3 credentials that fail).
    """
    data = store_for(platform.cache).read(LOCK_FILE)
    if data is None:
        return None
    try:
        content = json.loads(data)
        if content.get("released"):
            return None
        heartbeat = datetime.datetime.fromisoformat(content["heartbeat"])
    except (ValueError, KeyError, TypeError, AttributeError):
        return None
    return content if now() - heartbeat < stale_after else None


def _descendants(pid: int) -> list[Any]:
    """The processes started by ``pid``, and by them (psutil), or none if it is gone."""
    try:
        return psutil.Process(pid).children(recursive=True)
    except psutil.Error:
        return []


def running_qc_runner(pid: int | None) -> bool:
    """Whether ``pid`` is a live ``qc-runner run`` process; only answerable on Linux (``/proc``), else False."""
    if not pid:
        return False
    try:
        cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False
    return b"qc_runner.cli" in cmdline and b"run" in cmdline.split(b"\0")


def left_running_note(pid: int | None) -> str:
    """The note of a run a previous service left going.

    Its process is not killed: killing a pass mid-batch leaves the S3 run lock held (until its heartbeat is
    ``--lock-stale-after`` old, 6 hours) and loses the batch, while a pass left alone finishes, appends to the cache and
    releases the lock. A container restart has already ended it anyway.
    """
    if running_qc_runner(pid):
        return (
            f"The service restarted while this run was going. Its qc-runner process (pid {pid}) was left to finish: "
            "it holds the run lock until it ends, and its results reach the cache but are not followed here."
        )
    return "The service stopped while the run was going."


_MESSAGE = re.compile(r" (?:INFO|WARNING|ERROR|CRITICAL|DEBUG) qc_runner(?:\.[\w.]+)?: (.*)$")
"""A log line of any ``qc_runner`` logger (the lock messages come from ``qc_runner.lock``, the rest from
``qc_runner.cli``)."""
_PENDING = re.compile(r"^(\d+) sessions pending \(.*\); processing (\d+)\.$")
_DRY_PENDING = re.compile(r"^(\d+) sessions pending; listing (\d+)\.$")
_SESSION = re.compile(r"^(\S+) (passed|failed|warning|error) passed=")
_RUNNER_ERROR = re.compile(r"^(\S+) runner-error: ?(.*?)(?: seconds=\S+ peak_rss_mb=\d+)?$")
_UNSUPPORTED = re.compile(r"^unsupported: (\S+) (\S+)(?: seconds=\S+ peak_rss_mb=\d+)?$")
_TIMED_OUT = re.compile(r"^Sessions that timed out \(cached as errors\): (.*)\.$")
_LOCK_HELD = re.compile(r"^Another pass (holds|took) the run lock")
_ERROR_LINE = re.compile(r" (?:ERROR|CRITICAL) ")
_STARTED = re.compile(r"^started (\S+)$")
_PEAK = re.compile(r"\bpeak_rss_mb=(\d+)")


_COUNTS = re.compile(r"\b(passed|failed|warning|skipped|error)=(\d+)")
SEVERITY = ("runner-error", "timed-out", "failed", "error", "warning", "passed", "unsupported")
"""The order of a run's session results: the problems first."""


@dataclass(frozen=True)
class SessionResult:
    """What a run's log says about one session: its ``status`` (``passed``, ``failed``, ``warning``, ``error``,
    ``runner-error``, ``timed-out`` or ``unsupported``), its check counts, and the runner error's text or the
    unsupported version in ``detail``."""

    session_id: str
    status: str
    counts: dict[str, int] = field(default_factory=dict)
    detail: str = ""


def session_results(lines: Iterable[str]) -> list[SessionResult]:
    """The sessions of a run's log with their results, problems first (then in the order they ended)."""
    found: dict[str, SessionResult] = {}
    for line in lines:
        match = _MESSAGE.search(line.rstrip("\r\n"))
        if match is None:
            continue
        message = match.group(1)
        if result := _SESSION.match(message):
            counts = {name: int(value) for name, value in _COUNTS.findall(message)}
            found[result.group(1)] = SessionResult(result.group(1), result.group(2), counts)
        elif result := _RUNNER_ERROR.match(message):
            found[result.group(1)] = SessionResult(result.group(1), "runner-error", detail=result.group(2).strip())
        elif result := _UNSUPPORTED.match(message):
            found[result.group(1)] = SessionResult(result.group(1), "unsupported", detail=result.group(2))
        elif result := _TIMED_OUT.match(message):
            for session_id in result.group(1).split():
                found[session_id] = SessionResult(session_id, "timed-out")
    position = {session_id: index for index, session_id in enumerate(found)}
    return sorted(found.values(), key=lambda item: (SEVERITY.index(item.status), position[item.session_id]))


@dataclass
class Worker:
    """A worker of the run as the log shows it: ``qc-runner run`` starts a session when one of its ``--workers`` is
    free, so each ``started`` line takes the lowest free slot and each session's result line frees it."""

    slot: int
    session_id: str | None = None
    since: datetime.datetime | None = None
    last_peak_mb: int | None = None
    """The peak memory of the last session this slot finished (logged with its result); None before one."""

    def as_json(self, at: datetime.datetime) -> dict[str, Any]:
        # Read once: the run's thread may free the slot (setting both to None) while the page reads it.
        session_id, since = self.session_id, self.since
        return {
            "slot": self.slot,
            "session_id": session_id,
            "seconds": (at - since).total_seconds() if since is not None else None,
            "last_peak_mb": self.last_peak_mb,
        }


@dataclass
class LogParser:
    """Follows the output of ``qc-runner run`` for progress and the outcome of the pass."""

    pending: int | None = None
    planned: int | None = None
    done: int = 0
    statuses: collections.Counter = field(default_factory=collections.Counter)
    runner_errors: list[str] = field(default_factory=list)
    timed_out: list[str] = field(default_factory=list)
    unsupported: dict[str, str] = field(default_factory=dict)
    """Sessions whose inferred version is unsupported (not run, not cached, not a problem): id to version."""
    lock_held: bool = False
    last_error: str | None = None
    dry_run_listed: int = 0
    reasons: dict[str, str] = field(default_factory=dict)
    """Why each failing session failed: ``"runner error: <text>"`` or ``"timed out"``."""
    processed_ids: list[str] = field(default_factory=list)
    """The sessions given a QC result (passed, failed, warning or error, timed-out ones included: cached)."""
    workers: list[Worker] = field(default_factory=list)
    """The slots seen so far, by the ``started <id>`` lines; see :class:`Worker`."""
    peak_mb: int | None = None
    """The highest peak memory of a session of the run so far."""
    clock: Callable[[], datetime.datetime] = field(default=now, repr=False)

    def feed(self, line: str) -> None:
        line = line.rstrip("\r\n")
        match = _MESSAGE.search(line)
        if match is None:
            self._stdout(line)
            return
        message = match.group(1)
        if _ERROR_LINE.search(line):
            self.last_error = message
        if found := _STARTED.match(message):
            self._started(found.group(1))
        elif found := _PENDING.match(message):
            self.pending, self.planned = int(found.group(1)), int(found.group(2))
        elif found := _SESSION.match(message):
            self.done += 1
            self.statuses[found.group(2)] += 1
            self.processed_ids.append(found.group(1))
            self._finished(found.group(1), message)
        elif found := _RUNNER_ERROR.match(message):
            self.done += 1
            self.runner_errors.append(found.group(1))
            text = found.group(2).strip()
            self.reasons[found.group(1)] = f"runner error: {text[:REASON_CHARS]}" if text else "runner error"
            self._finished(found.group(1), message)
        elif found := _UNSUPPORTED.match(message):
            self.done += 1
            self.unsupported[found.group(1)] = found.group(2)
            self._finished(found.group(1), message)
        elif found := _TIMED_OUT.match(message):
            self.timed_out = found.group(1).split()
            for session_id in self.timed_out:
                self.reasons.setdefault(session_id, "timed out")
        elif _LOCK_HELD.match(message):
            self.lock_held = True

    def _started(self, session_id: str) -> None:
        free = next((worker for worker in self.workers if worker.session_id is None), None)
        if free is None:
            free = Worker(len(self.workers) + 1)
            self.workers.append(free)
        free.session_id, free.since = session_id, self.clock()

    def _finished(self, session_id: str, message: str) -> None:
        """Frees the slot of a session whose result line is ``message`` (its measures give the peak memory)."""
        peak = _PEAK.search(message)
        peak_mb = int(peak.group(1)) if peak else None
        if peak_mb is not None:
            self.peak_mb = max(self.peak_mb or 0, peak_mb)
        for worker in self.workers:
            if worker.session_id == session_id:
                worker.session_id, worker.since = None, None
                if peak_mb is not None:
                    worker.last_peak_mb = peak_mb
                return

    def _stdout(self, line: str) -> None:
        if found := _DRY_PENDING.match(line):
            self.pending, self.planned = int(found.group(1)), int(found.group(2))
        elif "\t" in line and self.planned is not None:
            self.dry_run_listed += 1
            self.done = self.dry_run_listed
        elif line.strip() and not line.startswith((" ", "Traceback")) and ":" in line and "Error" in line:
            self.last_error = line.strip()

    @property
    def failing(self) -> list[str]:
        return list(dict.fromkeys(self.timed_out + self.runner_errors))

    @property
    def processed(self) -> int:
        return self.statuses.total()

    @property
    def problems(self) -> int:
        return self.statuses["failed"] + self.statuses["error"]


@dataclass
class _Active:
    """A run of a platform; ``run_id`` is None while :meth:`RunManager.start` checks the lock."""

    run_id: int | None
    parser: LogParser
    process: Any = None


class RunManager:
    """Starts and follows the runs of each platform.

    Args:
        store: The state file.
        platforms: The platforms by id.
        snapshots: The session table and cache snapshots (expired after each run).
        data_dir: Where run logs and retry tables are written.
        platforms_path: The platforms config, passed to ``qc-runner run --platforms``.
        dry_run: Adds ``--dry-run`` to every run.
        max_runtime_hours: ``--max-runtime`` of every run (``QC_RUNNER_MAX_RUNTIME_HOURS``), unless the platform's
            ``run_args`` give one; None for no limit.
        worker_memory_gb: ``--worker-memory-gb`` of every run (``QC_RUNNER_WORKER_MEMORY_GB``), unless the platform's
            ``run_args`` give one; None to leave it to ``qc-runner run``'s default.
        back_off: Adds ``--back-off`` to every run but a retry (runner errors retried after 15, 30, 60 minutes, then
            flagged; see :mod:`qc_runner.runner_errors`). A retry run resets the sessions it retries.
        popen: Starts the subprocess (``subprocess.Popen``; tests pass a fake).
        lock_check: Returns the holder of a platform's run lock, or None (:func:`lock_holder`).
    """

    def __init__(
        self,
        store: Store,
        platforms: dict[str, Platform],
        snapshots: Snapshots,
        *,
        data_dir: Path,
        platforms_path: Path | None = None,
        dry_run: bool = False,
        max_runtime_hours: float | None = None,
        worker_memory_gb: float | None = None,
        back_off: bool = True,
        python: str = sys.executable,
        popen: Callable[..., Any] = subprocess.Popen,
        lock_check: Callable[[Platform], dict[str, Any] | None] = lock_holder,
    ):
        self.store = store
        self.platforms = platforms
        self.snapshots = snapshots
        self.data_dir = Path(data_dir)
        self.platforms_path = platforms_path
        self.dry_run = dry_run
        self.max_runtime_hours = max_runtime_hours
        self.worker_memory_gb = worker_memory_gb
        self.back_off = back_off
        self.python = python
        self.popen = popen
        self.lock_check = lock_check
        self._active: dict[str, _Active] = {}
        self._threads: dict[int, threading.Thread] = {}
        """The thread of each going run (dropped when it ends)."""
        self._lock = threading.Lock()
        self._stopping = False
        """Set by :meth:`stop_all`: the service is shutting down, no run starts any more."""

    # What is going.

    def active(self, platform_id: str) -> Run | None:
        with self._lock:
            active = self._active.get(platform_id)
        return None if active is None or active.run_id is None else self.store.run(active.run_id)

    def busy(self, platform_id: str) -> bool:
        """Whether a run of the platform is going (or being started)."""
        with self._lock:
            return platform_id in self._active

    def progress(self, platform_id: str) -> dict[str, Any] | None:
        with self._lock:
            active = self._active.get(platform_id)
        if active is None or active.run_id is None:
            return None
        parser = active.parser
        at = now()
        workers = [worker.as_json(at) for worker in list(parser.workers)]
        workers += [Worker(slot).as_json(at) for slot in range(len(workers) + 1, self.workers(platform_id) + 1)]
        return {
            "run_id": active.run_id,
            "done": parser.done,
            "planned": parser.planned,
            "pending": parser.pending,
            "workers": workers,
            "peak_mb": parser.peak_mb,
        }

    def workers(self, platform_id: str) -> int:
        """How many sessions a run of the platform processes at once (its ``--workers``)."""
        platform = self.platforms[platform_id]
        args = list(platform.run_args)
        for index, arg in enumerate(args):
            value = args[index + 1] if arg == "--workers" and index + 1 < len(args) else None
            if arg.startswith("--workers="):
                value = arg.split("=", 1)[1]
            if value is not None:
                try:
                    return max(int(value), 1)
                except ValueError:
                    break
        return platform.workers

    def retry_ids(self, platform_id: str) -> list[str]:
        """The sessions the last real run could not process or that timed out: what "Retry failed" runs."""
        run = self.store.last_run(platform_id, completed=True)
        return list(run.failing_ids) if run is not None else []

    def wait(self, run_id: int, timeout: float | None = None) -> None:
        with self._lock:
            thread = self._threads.get(run_id)
        if thread is not None:
            thread.join(timeout)

    def stop_all(self, join_timeout: float = STOP_JOIN) -> None:
        """Stops every going run, for the service's shutdown: no run starts any more, and each run's ``qc-runner run``
        is sent SIGTERM (on which it kills its sessions' QC processes and releases the S3 run lock), killed if it has
        not ended after ``TERM_GRACE`` seconds, and its thread waited for (at most ``join_timeout`` seconds), so the
        run is recorded as ended. Without this a container restart would SIGKILL the pass with the lock held, and the
        next passes would wait for its heartbeat to go stale (``LOCK_STALE_AFTER``). Within compose's
        ``stop_grace_period`` (60 s): ``TERM_GRACE`` + ``join_timeout`` when the pass ends on SIGTERM."""
        with self._lock:
            self._stopping = True
            going = [(active, self._threads.get(active.run_id)) for active in self._active.values()]
        for active, thread in going:
            if active.process is not None:
                logger.info("Stopping run %s: the service is shutting down.", active.run_id)
                self._kill(active.process)
            if thread is not None:
                thread.join(join_timeout)
                if thread.is_alive():
                    logger.warning("Run %s had not ended %g s after it was stopped.", active.run_id, join_timeout)

    # Starting a run.

    def command(
        self,
        platform: Platform,
        *,
        retry_file: str | None = None,
        session_table: str | None = None,
        trigger: str = SCHEDULED,
        retry: Sequence[str] = (),
    ) -> list[str]:
        """The ``qc-runner run`` command line of a run. The ids to re-run go in ``retry_file``, never on the command
        line, which has a length limit (32k characters on Windows). A retry run has no ``--back-off``. ``retry`` are
        the few queued sessions the back-off would hold (flagged, or waiting for their automatic retry): named with
        ``--retry``, the pass runs them and resets their record, as a manual retry does."""
        command = [self.python, "-m", "qc_runner.cli", "run", "--pipeline", platform.pipeline]
        table = session_table or platform.session_table
        if table:
            command += ["--session-table", table]
        command += ["--output", platform.output]
        for prefix, folder in platform.mounts.items():
            command += ["--mount", f"{prefix}={folder}"]
        if self.platforms_path is not None:
            command += ["--platforms", str(self.platforms_path)]
        command += ["--platform", platform.id, *platform.run_args]
        if "--workers" not in platform.run_args:
            command += ["--workers", str(platform.workers)]
        if self.worker_memory_gb is not None and "--worker-memory-gb" not in platform.run_args:
            command += ["--worker-memory-gb", f"{self.worker_memory_gb:g}"]
        if self.max_runtime_hours is not None and "--max-runtime" not in platform.run_args:
            command += ["--max-runtime", f"{self.max_runtime_hours:g}"]
        if self.back_off and trigger != RETRY and "--back-off" not in platform.run_args:
            command.append("--back-off")
        if retry_file:
            command += ["--retry-file", retry_file]
        if retry:
            command += ["--retry", *retry]
        if self.dry_run:
            command.append("--dry-run")
        return command

    def start(self, platform_id: str, trigger: str, ids: Sequence[str] | None = None) -> Run | None:
        """Starts a run, or records why it did not start. A retry run re-runs ``ids`` (the flagged sessions retried by
        hand), else the sessions the last run could not process; it resets their runner-error record.

        A scheduled pass while a run is going, here or in another process (the S3 run lock), records nothing and
        returns None. A manual run while the S3 lock is held is recorded as skipped; a run whose lock cannot be read is
        recorded as failed.

        Raises:
            Paused: For any run while the platform is paused (checked again under the lock, so a pause that lands
                while the run is being started still stops it).
            Busy: For a manual or retry run while this service runs one for the platform, or is shutting down.
            NothingToRetry: For a retry run when the last run left nothing to retry.
        """
        platform = self.platforms[platform_id]
        if self.store.paused(platform_id) is not None:
            raise Paused("The platform is paused.")
        # Only the check-and-set is under the lock; the lock read (S3) is not, so progress() and active() never wait
        # on it. The reserved slot (run_id None) keeps a second start out.
        with self._lock:
            if self.store.paused(platform_id) is not None:
                raise Paused("The platform is paused.")
            busy = platform_id in self._active or self._stopping
            if not busy:
                slot = _Active(None, LogParser())
                self._active[platform_id] = slot
        if busy:
            if trigger == SCHEDULED:
                logger.debug("Not starting a pass of %s: one is going.", platform_id)
                return None
            raise Busy("A run is going.")
        try:
            if trigger == RETRY:
                retry_ids = list(dict.fromkeys(ids)) if ids is not None else self.retry_ids(platform_id)
                if not retry_ids:
                    raise NothingToRetry("The last run left no session to retry.")
            else:
                retry_ids = sorted(self.store.queued(platform_id))
            # Every start counts, even one the S3 lock stops: the next scheduled pass is an interval later.
            self.store.set_setting(platform_id, LAST_STARTED, now().isoformat())
            try:
                holder = self.lock_check(platform)
            except Exception as error:
                holder, note = None, f"Could not read the run lock in {platform.cache}: {type(error).__name__}: {error}"
            else:
                note = SKIPPED_NOTE if holder is not None else None
            if note is None:
                run = self.store.create_run(platform_id, trigger, dry_run=self.dry_run, retry_ids=retry_ids)
        except BaseException:
            self._release(platform_id, slot)
            raise
        if note is not None:
            self._release(platform_id, slot)
            if holder is not None and trigger == SCHEDULED:
                logger.debug("Not starting a pass of %s: another process holds the run lock.", platform_id)
                return None
            return self._not_started(platform, trigger, SKIPPED if holder is not None else FAILED, note)
        thread = threading.Thread(
            target=self._execute, args=(platform, run, retry_ids), daemon=True, name=f"run-{run.id}"
        )
        with self._lock:
            slot.run_id = run.id
            self._threads[run.id] = thread
        logger.info("Started run %d of %s (%s).", run.id, platform_id, trigger)
        thread.start()
        return run

    def _release(self, platform_id: str, slot: _Active) -> None:
        with self._lock:
            if self._active.get(platform_id) is slot:
                del self._active[platform_id]

    def _not_started(self, platform: Platform, trigger: str, status: str, note: str) -> Run:
        """Records a run that did not start. A scheduled one that failed the same way as the platform's last run
        (the run lock unreadable at every interval) updates that row (its count and last time) instead of adding one."""
        last = self.store.last_run(platform.id)
        if (
            trigger == SCHEDULED
            and last is not None
            and last.trigger == SCHEDULED
            and last.status == status
            and last.note == note
            and last.pid is None
            and last.dry_run == self.dry_run
        ):
            self.store.update_run(last.id, attempts=last.attempts + 1, ended=now())
            logger.warning(
                "Run %d of %s did not start again (%d times): %s", last.id, platform.id, last.attempts + 1, note
            )
            run = self.store.run(last.id)
            assert run is not None
            return run
        run = self.store.create_run(platform.id, trigger, status=status, ended=now(), note=note, dry_run=self.dry_run)
        logger.warning("Run %d of %s did not start: %s", run.id, platform.id, note)
        return run

    def prune(self) -> list[int]:
        """Deletes the runs older than ``RUNS_KEPT`` with their logs and retry files; returns their ids."""
        ids = self.store.prune_runs(now() - RUNS_KEPT)
        for run_id in ids:
            self._delete_files(run_id)
        return ids

    def _delete_files(self, run_id: int) -> None:
        for path in (
            self.data_dir / "logs" / f"run-{run_id}.log",
            self.data_dir / "retry" / f"run-{run_id}.ids",
            self.data_dir / "retry" / f"run-{run_id}.parquet",
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not delete %s.", path)

    def _held_queued(self, platform: Platform, trigger: str, ids: Sequence[str]) -> list[str]:
        """The sessions queued by hand that ``--back-off`` would leave out (flagged, or in back-off): a session
        queued by hand runs on the next pass, so these are named with ``--retry`` (a manual retry)."""
        if trigger == RETRY or not ids or not (self.back_off or "--back-off" in platform.run_args):
            return []
        held = held_back(read_runner_errors(platform.cache), now())
        return sorted(set(ids) & held)

    def _retry_file(self, run_id: int, ids: Sequence[str]) -> str | None:
        """Writes the ids to re-run, one per line, for ``qc-runner run --retry-file``."""
        if not ids:
            return None
        path = self.data_dir / "retry" / f"run-{run_id}.ids"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(f"{session_id}\n" for session_id in ids), encoding="utf-8")
        return str(path)

    def _environment(self) -> dict[str, str]:
        """The child's environment: the service's, without any webhook secret."""
        secrets = {p.notifications.webhook_env for p in self.platforms.values() if p.notifications.webhook_env}
        env = {
            name: value
            for name, value in os.environ.items()
            if name not in secrets and not (name.startswith("QC_RUNNER_") and name.endswith("_TEAMS_WEBHOOK"))
        }
        return {**env, "PYTHONUNBUFFERED": "1", "PYTHONIOENCODING": "utf-8"}

    def _retry_table(self, platform: Platform, run_id: int, ids: Iterable[str]) -> str | None:
        """Writes a session table of just the sessions to retry, so the retry run takes on only those.

        Each row keeps its version from the metadata, in the platform's ``version_column`` or, for a platform that
        has none (its versions come from the metadata database), in ``TABLE_VERSION_COLUMN``, which ``qc-runner run``
        reads from a ``--session-table`` in that case: without it every session would have no version and be left out
        as unsupported."""
        snapshot = self.snapshots.load(platform.id)
        wanted = set(ids)
        rows = [row for row in (snapshot.rows if snapshot else []) if row.session_id in wanted]
        if not rows:
            logger.warning("Retry run %d: the sessions to retry are not in the session table snapshot.", run_id)
            return None
        version_column = platform.version_column or TABLE_VERSION_COLUMN
        records = [
            {
                "session_id": row.session_id,
                "raw_s3_location": row.raw_s3_location,
                "data_contract_version": row.data_contract_version,
                "date": row.date,
                version_column: row.version,
            }
            for row in rows
        ]
        schema = pa.schema(
            [pa.field(name, pa.timestamp("us", tz="UTC") if name == "date" else pa.string()) for name in records[0]]
        )
        assert set(REQUIRED_COLUMNS) <= set(schema.names)
        path = self.data_dir / "retry" / f"run-{run_id}.parquet"
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(records, schema=schema), path)
        return str(path)

    def _execute(self, platform: Platform, run: Run, retry_ids: list[str]) -> None:
        with self._lock:
            active = self._active[platform.id]
        parser = active.parser
        process = None
        tail: collections.deque[str] = collections.deque(maxlen=TAIL_LINES)
        code: int | None = None
        failure: str | None = None
        log_path = self.data_dir / "logs" / f"run-{run.id}.log"
        try:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            table = self._retry_table(platform, run.id, retry_ids) if run.trigger == RETRY else None
            command = self.command(
                platform,
                retry_file=self._retry_file(run.id, retry_ids),
                session_table=table,
                trigger=run.trigger,
                retry=self._held_queued(platform, run.trigger, retry_ids),
            )
            env = self._environment()
            process = self.popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
            )
            active.process = process
            if self._stopping:  # stop_all() came between the start and the Popen: it did not see this process
                self._kill(process)
            self.store.update_run(run.id, pid=process.pid)
            last_write = 0.0
            with open(log_path, "w", encoding="utf-8") as log:
                log.write(" ".join(command) + "\n")
                if retry_ids:
                    log.write(f"({len(retry_ids)} sessions to re-run, listed in the --retry-file)\n")
                for line in process.stdout:
                    log.write(line)
                    log.flush()
                    tail.append(line.rstrip("\r\n"))
                    parser.feed(line)
                    if time.monotonic() - last_write >= PROGRESS_EVERY:
                        last_write = time.monotonic()
                        self.store.update_run(run.id, pending=parser.pending, planned=parser.planned, done=parser.done)
            code = process.wait()
        except Exception as error:
            logger.exception("Run %d of %s failed to run.", run.id, platform.id)
            started = process is not None
            if started:
                self._kill(process)
            what = "was stopped" if started else "could not start"
            failure = f"The run {what}: {type(error).__name__}: {error}"
            tail.append(failure)
        finally:
            self._finish(platform, run, parser, code, failure, list(tail))

    @staticmethod
    def _kill(process: Any) -> None:
        """Stops a child whose output can no longer be followed, so it does not run on untracked.

        It is sent SIGTERM first, on which ``qc-runner run`` kills its sessions' QC processes and releases the run
        lock. If it has not ended after ``TERM_GRACE`` seconds, it is killed. Either way, the processes it had started
        (looked up before the SIGTERM: on Windows ``terminate()`` kills it at once, and its children are no longer
        found through it) and those found when it is killed are killed if still alive: the QC processes run in their
        own sessions, so stopping the run alone could leave them running.
        """
        try:
            if process.poll() is not None:
                return
            descendants = _descendants(process.pid)
            try:
                process.terminate()
                try:
                    process.wait(timeout=TERM_GRACE)
                except subprocess.TimeoutExpired:
                    descendants += _descendants(process.pid)
                    process.kill()
                    process.wait(timeout=30)
            finally:  # even if the last wait times out
                for descendant in descendants:
                    try:
                        descendant.kill()  # psutil checks the process is still the same one (no reused pid is hit)
                    except Exception:
                        pass
        except Exception:
            logger.exception("Could not kill the run's process %s.", getattr(process, "pid", "?"))

    def _finish(
        self, platform: Platform, run: Run, parser: LogParser, code: int | None, failure: str | None, tail: list[str]
    ) -> None:
        if failure is not None:
            status, note = FAILED, failure
        elif parser.lock_held:
            status, note = SKIPPED, SKIPPED_NOTE
        elif code == 0:
            status, note = FINISHED, None
        else:
            status = FAILED
            note = parser.last_error or f"qc-runner exited with code {code}."
        self.store.update_run(
            run.id,
            status=status,
            note=note,
            ended=now(),
            exit_code=code,
            pending=parser.pending,
            planned=parser.planned,
            done=parser.done,
            sessions_processed=parser.processed,
            problems=parser.problems,
            runner_errors=len(parser.runner_errors),
            failing_ids=parser.failing,
            failure_reasons={session: parser.reasons.get(session, "runner error") for session in parser.failing},
            log_tail="\n".join(tail),
        )
        if status == FINISHED:
            self.store.set_setting(platform.id, LAST_CHECKED, now().isoformat())
        if not run.dry_run and status == FINISHED and code == 0:
            # The queued sessions this run gave a QC result (or found unsupported) leave the queue now, so the next
            # pass does not run them again before a snapshot reload would have dropped them. Only after a pass that
            # ran to its end: a session's result line is logged before its batch is appended to the cache, so in a
            # pass that failed (a cache write, a lost lock, SIGTERM) it may not be in the cache; it stays queued until
            # a snapshot shows it there (Service._on_snapshot).
            done = (set(parser.processed_ids) | set(parser.unsupported)) & set(self.store.queued(platform.id))
            if done:
                self.store.dequeue(platform.id, sorted(done))
        dropped = run.trigger == SCHEDULED and (status == SKIPPED or (status == FINISHED and _found_nothing(parser)))
        if dropped:
            # A scheduled pass that did no work (nothing pending, or another process held the lock) is not history.
            self.store.delete_run(run.id)
            self._delete_files(run.id)
        with self._lock:
            self._active.pop(platform.id, None)
        self.snapshots.expire(platform.id)
        try:
            self.prune()
        except Exception:
            logger.exception("Could not prune the old runs.")
        if not dropped:
            finished = self.store.run(run.id)
            assert finished is not None and finished.status != RUNNING
        logger.log(
            logging.DEBUG if dropped else logging.INFO,
            "Run %d of %s ended: %s (exit code %s)%s.",
            run.id,
            platform.id,
            status,
            code,
            "; nothing was pending, so it is not kept" if dropped and status == FINISHED else "",
        )
        with self._lock:
            self._threads.pop(run.id, None)


def _found_nothing(parser: LogParser) -> bool:
    """Whether a pass found nothing to do: no session pending, so nothing processed and no runner error."""
    return (
        parser.pending == 0
        and not parser.done
        and not parser.failing
        and not parser.unsupported
        and not parser.statuses.total()
    )


class Scheduler:
    """Starts a pass of each platform every ``every`` (counted from the start of the last pass), and has the
    ``reporter`` send the daily reports.

    A thread calls :meth:`tick` every ``interval`` seconds. A pass is started when ``every`` has passed since the last
    one started, the platform is not paused and no pass is going; otherwise the tick does nothing and records nothing.
    Without ``every`` (``QC_RUNNER_INTERVAL_MINUTES`` empty or 0) no pass starts by itself. After a restart the first
    pass is due ``every`` after the last one started (at once when that is longer ago).
    """

    def __init__(
        self,
        manager: RunManager,
        platforms: dict[str, Platform],
        *,
        every: datetime.timedelta | None = datetime.timedelta(minutes=15),
        tz: datetime.tzinfo | None = None,
        interval: float = 20.0,
        clock: Callable[[], datetime.datetime] | None = None,
        reporter: Any = None,
    ):
        self.manager = manager
        self.platforms = platforms
        self.every = every
        self.reporter = reporter
        self.tz = tz
        self.interval = interval
        self.clock = clock or (lambda: datetime.datetime.now(self.tz).astimezone(self.tz))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def last_started(self, platform_id: str) -> datetime.datetime | None:
        value = self.manager.store.setting(platform_id, LAST_STARTED)
        try:
            return datetime.datetime.fromisoformat(value) if value else None
        except ValueError:
            return None

    def due(self, platform_id: str) -> datetime.datetime | None:
        """When the next pass is due, for display (it may be in the past while one is going; now when none ever
        started); None without automatic passes. :meth:`tick` decides from the last start itself."""
        if self.every is None:
            return None
        last = self.last_started(platform_id)
        return self.clock() if last is None else last + self.every

    def is_due(self, platform_id: str, at: datetime.datetime) -> bool:
        """Whether a pass is due at ``at``: none ever started, or ``every`` has passed since the last start."""
        if self.every is None:
            return False
        last = self.last_started(platform_id)
        return last is None or at >= last + self.every

    def tick(self, at: datetime.datetime | None = None) -> list[Run]:
        at = at or self.clock()
        started = []
        for platform_id in self.platforms:
            if not self.is_due(platform_id, at) or self.manager.busy(platform_id):
                continue
            if self.manager.store.paused(platform_id) is not None:
                continue
            try:
                run = self.manager.start(platform_id, SCHEDULED)
            except Paused:
                continue
            except Exception:
                logger.exception("Could not start a pass of %s.", platform_id)
                run = None
            # Counted from this tick (the manager also records the start), so a pass the lock or an error stopped is
            # tried again an interval later, not at every tick.
            self.manager.store.set_setting(platform_id, LAST_STARTED, at.isoformat())
            if run is not None:
                started.append(run)
        if self.reporter is not None:
            try:
                self.reporter.tick(at)
            except Exception:
                logger.exception("Could not send the daily reports.")
        return started

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, daemon=True, name="scheduler")
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception:
                logger.exception("Scheduler tick failed.")

    def stop(self) -> None:
        self._stop.set()
