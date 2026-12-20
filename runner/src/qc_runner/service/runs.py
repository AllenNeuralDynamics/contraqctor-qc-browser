"""Starting runs: each run is a ``qc-runner run`` subprocess, so the web process stays responsive and a crash of the
pass cannot take it down. Its output is parsed for progress and saved as the run's log.

A run is not started while the platform's S3 run lock is held by a live pass (its heartbeat newer than
``LOCK_STALE_AFTER``) or while this service already runs one: it is recorded as skipped instead.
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

from qc_runner.discover import REQUIRED_COLUMNS
from qc_runner.lock import LOCK_FILE, store_for
from qc_runner.platforms import Platform
from qc_runner.service import notify
from qc_runner.service.events import Events
from qc_runner.service.stats import Snapshots, problems_by_rig
from qc_runner.service.store import FAILED, FINISHED, NIGHTLY, RETRY, RUNNING, SKIPPED, Run, Store, now

logger = logging.getLogger(__name__)

LOCK_STALE_AFTER = datetime.timedelta(hours=6)
"""The default ``--lock-stale-after`` of ``qc-runner run``."""
TAIL_LINES = 400
"""Lines of a run's output kept as its log tail."""
PROGRESS_EVERY = 2.0
"""Seconds between progress writes to the state file while a run goes."""
SKIPPED_NOTE = "Skipped: previous run still going"
TERM_GRACE = 15.0
"""Seconds a run is given to stop after SIGTERM (it kills its sessions and releases the lock) before it is killed."""


class Busy(RuntimeError):
    """A run of this platform is already going."""


class NothingToRetry(RuntimeError):
    """The last run left no session to retry."""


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
        heartbeat = datetime.datetime.fromisoformat(content["heartbeat"])
    except (ValueError, KeyError, TypeError):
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
_RUNNER_ERROR = re.compile(r"^(\S+) runner-error:")
_UNSUPPORTED = re.compile(r"^unsupported: (\S+) (\S+)(?: seconds=\S+ peak_rss_mb=\d+)?$")
_TIMED_OUT = re.compile(r"^Sessions that timed out \(cached as errors\): (.*)\.$")
_LOCK_HELD = re.compile(r"^Another pass (holds|took) the run lock")
_ERROR_LINE = re.compile(r" (?:ERROR|CRITICAL) ")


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

    def feed(self, line: str) -> None:
        line = line.rstrip("\r\n")
        match = _MESSAGE.search(line)
        if match is None:
            self._stdout(line)
            return
        message = match.group(1)
        if _ERROR_LINE.search(line):
            self.last_error = message
        if found := _PENDING.match(message):
            self.pending, self.planned = int(found.group(1)), int(found.group(2))
        elif found := _SESSION.match(message):
            self.done += 1
            self.statuses[found.group(2)] += 1
        elif found := _RUNNER_ERROR.match(message):
            self.done += 1
            self.runner_errors.append(found.group(1))
        elif found := _UNSUPPORTED.match(message):
            self.done += 1
            self.unsupported[found.group(1)] = found.group(2)
        elif found := _TIMED_OUT.match(message):
            self.timed_out = found.group(1).split()
        elif _LOCK_HELD.match(message):
            self.lock_held = True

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
        events: Sends the notifications.
        snapshots: The session table and cache snapshots (expired after each run).
        data_dir: Where run logs and retry tables are written.
        platforms_path: The platforms config, passed to ``qc-runner run --platforms``.
        dry_run: Adds ``--dry-run`` to every run.
        max_runtime_hours: ``--max-runtime`` of every run (``QC_RUNNER_MAX_RUNTIME_HOURS``), unless the platform's
            ``run_args`` give one; None for no limit.
        worker_memory_gb: ``--worker-memory-gb`` of every run (``QC_RUNNER_WORKER_MEMORY_GB``), unless the platform's
            ``run_args`` give one; None to leave it to ``qc-runner run``'s default.
        popen: Starts the subprocess (``subprocess.Popen``; tests pass a fake).
        lock_check: Returns the holder of a platform's run lock, or None (:func:`lock_holder`).
        link: Builds the URL of a run's page for the notifications, or None.
    """

    def __init__(
        self,
        store: Store,
        platforms: dict[str, Platform],
        events: Events,
        snapshots: Snapshots,
        *,
        data_dir: Path,
        platforms_path: Path | None = None,
        dry_run: bool = False,
        max_runtime_hours: float | None = None,
        worker_memory_gb: float | None = None,
        python: str = sys.executable,
        popen: Callable[..., Any] = subprocess.Popen,
        lock_check: Callable[[Platform], dict[str, Any] | None] = lock_holder,
        link: Callable[[str, int | None], str | None] = lambda platform, run: None,
    ):
        self.store = store
        self.platforms = platforms
        self.events = events
        self.snapshots = snapshots
        self.data_dir = Path(data_dir)
        self.platforms_path = platforms_path
        self.dry_run = dry_run
        self.max_runtime_hours = max_runtime_hours
        self.worker_memory_gb = worker_memory_gb
        self.python = python
        self.popen = popen
        self.lock_check = lock_check
        self.link = link
        self._active: dict[str, _Active] = {}
        self._threads: dict[int, threading.Thread] = {}
        self._lock = threading.Lock()

    # What is going.

    def active(self, platform_id: str) -> Run | None:
        with self._lock:
            active = self._active.get(platform_id)
        return None if active is None or active.run_id is None else self.store.run(active.run_id)

    def progress(self, platform_id: str) -> dict[str, Any] | None:
        with self._lock:
            active = self._active.get(platform_id)
        if active is None or active.run_id is None:
            return None
        parser = active.parser
        return {"run_id": active.run_id, "done": parser.done, "planned": parser.planned, "pending": parser.pending}

    def retry_ids(self, platform_id: str) -> list[str]:
        """The sessions the last real run could not process or that timed out: what "Retry failed" runs."""
        run = self.store.last_run(platform_id, completed=True)
        return list(run.failing_ids) if run is not None else []

    def wait(self, run_id: int, timeout: float | None = None) -> None:
        thread = self._threads.get(run_id)
        if thread is not None:
            thread.join(timeout)

    # Starting a run.

    def command(
        self, platform: Platform, *, retry_file: str | None = None, session_table: str | None = None
    ) -> list[str]:
        """The ``qc-runner run`` command line of a run. The ids to re-run go in ``retry_file``, never on the command
        line, which has a length limit (32k characters on Windows)."""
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
        if retry_file:
            command += ["--retry-file", retry_file]
        if self.dry_run:
            command.append("--dry-run")
        return command

    def start(self, platform_id: str, trigger: str) -> Run:
        """Starts a run, or records why it did not start.

        A nightly run while one is going, or any run while the S3 lock is held, is recorded as skipped; a run whose
        lock cannot be read is recorded as failed. Both are notified.

        Raises:
            Busy: For a manual or retry run while this service runs one for the platform.
            NothingToRetry: For a retry run when the last run left nothing to retry.
        """
        platform = self.platforms[platform_id]
        # Only the check-and-set is under the lock; the lock read (S3) and the notifications (Teams) are not, so
        # progress() and active() never wait on them. The reserved slot (run_id None) keeps a second start out.
        with self._lock:
            busy = platform_id in self._active
            if not busy:
                slot = _Active(None, LogParser())
                self._active[platform_id] = slot
        if busy:
            if trigger != NIGHTLY:
                raise Busy("A run is going.")
            return self._not_started(platform, trigger, SKIPPED, SKIPPED_NOTE)
        try:
            if trigger == RETRY:
                retry_ids = self.retry_ids(platform_id)
                if not retry_ids:
                    raise NothingToRetry("The last run left no session to retry.")
            else:
                retry_ids = sorted(self.store.queued(platform_id))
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
        run = self.store.create_run(platform.id, trigger, status=status, ended=now(), note=note, dry_run=self.dry_run)
        logger.warning("Run %d of %s did not start: %s", run.id, platform.id, note)
        self.events.emit(
            platform.id,
            "could_not_start",
            notify.could_not_start_message(platform, run, note, self.link(platform.id, run.id)),
        )
        return run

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
        """Writes a session table of just the sessions to retry, so the retry run takes on only those."""
        snapshot = self.snapshots.load(platform.id)
        wanted = set(ids)
        rows = [row for row in (snapshot.rows if snapshot else []) if row.session_id in wanted]
        if not rows:
            logger.warning("Retry run %d: the sessions to retry are not in the session table snapshot.", run_id)
            return None
        records = [
            {
                "session_id": row.session_id,
                "raw_s3_location": row.raw_s3_location,
                "data_contract_version": row.data_contract_version,
                "date": row.date,
                **({platform.version_column: row.version} if platform.version_column else {}),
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
            command = self.command(platform, retry_file=self._retry_file(run.id, retry_ids), session_table=table)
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
            log_tail="\n".join(tail),
        )
        with self._lock:
            self._active.pop(platform.id, None)
        self.snapshots.expire(platform.id)
        finished = self.store.run(run.id)
        assert finished is not None and finished.status != RUNNING
        logger.info("Run %d of %s ended: %s (exit code %s).", run.id, platform.id, status, code)
        self._notify(platform, finished)

    def _notify(self, platform: Platform, run: Run) -> None:
        link = self.link(platform.id, run.id)
        if run.status in (FAILED, SKIPPED):
            reason = run.note or "The run did not complete."
            self.events.emit(
                platform.id, "could_not_start", notify.could_not_start_message(platform, run, reason, link)
            )
        elif run.runner_errors:
            self.events.emit(platform.id, "runner_errors", notify.runner_errors_message(platform, run, link))
        if (
            run.status == FINISHED
            and run.trigger == NIGHTLY
            and not run.dry_run
            and self.store.toggles(platform.id).get("daily_summary")
        ):
            snapshot = self.snapshots.load(platform.id, fresh=True)
            if snapshot is not None and snapshot.error is None:
                by_rig = problems_by_rig(snapshot, run.started)
                self.events.emit(
                    platform.id, "daily_summary", notify.daily_summary_message(platform, by_rig, run.started)
                )


class Scheduler:
    """Starts each platform's nightly run at its ``schedule`` (HH:MM, in ``tz``, the local time zone by default).

    A thread calls :meth:`tick` every ``interval`` seconds; a run due since the last tick is started (or recorded as
    skipped). Missed nights while the service was down are not caught up: the next run is the next HH:MM.
    """

    def __init__(
        self,
        manager: RunManager,
        platforms: dict[str, Platform],
        *,
        tz: datetime.tzinfo | None = None,
        interval: float = 20.0,
        clock: Callable[[], datetime.datetime] | None = None,
    ):
        self.manager = manager
        self.platforms = platforms
        self.tz = tz
        self.interval = interval
        self.clock = clock or (lambda: datetime.datetime.now(self.tz).astimezone(self.tz))
        self._due: dict[str, datetime.datetime | None] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def next_run(self, platform: Platform, after: datetime.datetime | None = None) -> datetime.datetime | None:
        if not platform.schedule:
            return None
        after = after or self.clock()
        hours, minutes = (int(part) for part in platform.schedule.split(":"))
        due = after.replace(hour=hours, minute=minutes, second=0, microsecond=0)
        return due if due > after else due + datetime.timedelta(days=1)

    def due(self, platform_id: str) -> datetime.datetime | None:
        if platform_id not in self._due:
            self._due[platform_id] = self.next_run(self.platforms[platform_id])
        return self._due[platform_id]

    def tick(self, at: datetime.datetime | None = None) -> list[Run]:
        at = at or self.clock()
        started = []
        for platform_id, platform in self.platforms.items():
            due = self.due(platform_id)
            if due is None or at < due:
                continue
            self._due[platform_id] = self.next_run(platform, at)
            try:
                started.append(self.manager.start(platform_id, NIGHTLY))
            except Exception:
                logger.exception("Could not start the nightly run of %s.", platform_id)
        return started

    def start(self) -> None:
        for platform_id in self.platforms:
            self.due(platform_id)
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
