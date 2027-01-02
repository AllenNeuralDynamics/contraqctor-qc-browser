"""Running one session's QC in a subprocess with a timeout.

Whatever the pipeline does (raise, exit, hang or write nothing), the session ends up with a results folder,
``<output>/<asset name>/`` holding ``results.json`` and ``assets/``: when the subprocess does not leave fresh results,
the runner writes one holding a single ``error`` result (group ``"runner"``) with the reason and the tail of the
subprocess's stderr. The one exception is a session whose inferred version the platform does not support (the child
exits with code 3 and prints ``QC-RUNNER-UNSUPPORTED <version>``): nothing is written for it. Only a failure to write
or read that folder itself (for example the output bucket being unreachable) raises.

With a memory cap, a watchdog samples the resident memory of the subprocess and of every process it started every
``WATCHDOG_INTERVAL`` seconds; over the cap, the whole tree is killed and the error result says
``stopped at <cap> GB``. Every session is measured: its wall time and the peak of those samples.

:func:`process_session` may be called from several threads at once (the runner's workers): each call drives its own
subprocess, and the forwarding of a child's stdout to the runner's is serialized. A ``cancel`` event set by the caller
(the pass stopping) kills the subprocess tree at the next watchdog tick; nothing is written for that session and
:class:`Cancelled` is raised.
"""

import datetime
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

import psutil
from contraqctor.qc.base import Result, Status
from contraqctor.qc.results import ResultsFile, read_results, write_results

from qc_runner.child import IMPORTED_RESULTS_EXIT, RUNNER_SETUP_FAILED, UNSUPPORTED_MARKER, UNSUPPORTED_VERSION
from qc_runner.discover import SessionRow
from qc_runner.storage import _as_path, publish_results, temporary_folder

logger = logging.getLogger(__name__)

GROUP = "runner"
SUITE = __name__
TEST = "process_session"
TRACEBACK_LIMIT = 20 * 1024
"""Most bytes of the subprocess's stderr kept in an error result's traceback (the tail is kept)."""
TRUNCATED = "[... earlier output truncated]\n"
_LAST_LINE_LIMIT = 500
FRESHNESS_TOLERANCE = datetime.timedelta(seconds=2)
"""Slack in telling fresh results from an earlier run's, for ``created`` timestamps stored truncated or rounded."""
WATCHDOG_INTERVAL = 1.0
"""Seconds between two samples of a session's memory."""
GB = 1024**3
"""Bytes in the GB of ``--worker-memory-gb`` and of the ``stopped at <cap> GB`` message (a GiB)."""
_forward_lock = threading.Lock()


class QCProcessError(Exception):
    """Why a session's QC subprocess left no results; recorded as the error of the runner's ``error`` result."""


class Cancelled(RuntimeError):
    """The session was cancelled (its ``cancel`` event set): its QC process was killed and nothing was written."""


class ChildSetupError(RuntimeError):
    """The QC subprocess could not set up (exit code 4): a runner error, nothing is written for the session."""


@dataclass
class Processed:
    """A processed session: its row, the URL of its results folder (``<output>/<asset name>``), the results read
    from it, and whether its QC process timed out.

    For a session whose inferred version the platform does not support, ``unsupported_version`` is that version,
    ``results`` is None and no results folder was written. ``seconds`` is the wall time of the QC process and
    ``peak_rss_bytes`` the most resident memory it and its own processes were seen using together (sampled every
    ``WATCHDOG_INTERVAL``); ``stopped_for_memory`` tells that it was killed over its memory cap (its results are
    the runner's error result)."""

    row: SessionRow
    location: str
    results: ResultsFile | None
    timed_out: bool = False
    unsupported_version: str | None = None
    seconds: float = 0.0
    peak_rss_bytes: int = 0
    stopped_for_memory: bool = False


@dataclass
class _Outcome:
    """What became of the QC subprocess."""

    code: int | None
    """The exit code; None when the runner killed it (timeout or memory cap)."""
    stderr: str
    unsupported: str | None
    seconds: float
    peak_rss_bytes: int
    stopped_for_memory: bool = False


def _tail(stderr: IO[bytes]) -> str:
    """Returns the end of the captured stderr, at most ``TRACEBACK_LIMIT`` bytes plus a truncation marker."""
    stderr.seek(0, os.SEEK_END)
    size = stderr.tell()
    stderr.seek(max(size - TRACEBACK_LIMIT, 0))
    text = stderr.read().decode("utf-8", errors="ignore")
    return TRUNCATED + text if size > TRACEBACK_LIMIT else text


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:_LAST_LINE_LIMIT] if lines else ""


def _descendants(process: subprocess.Popen) -> list[psutil.Process]:
    try:
        return psutil.Process(process.pid).children(recursive=True)
    except psutil.Error:
        return []


def _kill_tree(process: subprocess.Popen) -> None:
    """Kills the subprocess and the processes it started (pipelines may start their own): on POSIX every process in
    its session, and everywhere the descendants still attached to it."""
    descendants = _descendants(process)
    if sys.platform == "win32":
        process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            process.kill()
    for descendant in descendants:
        try:
            descendant.kill()
        except psutil.Error:
            pass


def _tree_rss(root: psutil.Process | None) -> int:
    """The resident memory of ``root`` and of its descendants, in bytes (0 for processes that already exited)."""
    if root is None:
        return 0
    total = 0
    try:
        processes = [root, *root.children(recursive=True)]
    except psutil.Error:
        return 0
    for member in processes:
        try:
            total += member.memory_info().rss
        except psutil.Error:
            pass
    return total


def _unsupported(stdout: IO[bytes]) -> str | None:
    """The version of the child's ``QC-RUNNER-UNSUPPORTED <version>`` stdout line, if it printed one."""
    stdout.seek(0)
    for raw in stdout:
        marker, _, version = raw.decode("utf-8", errors="ignore").strip().partition(" ")
        if marker == UNSUPPORTED_MARKER and version.strip():
            return version.strip()
    return None


def _forward(stdout: IO[bytes]) -> None:
    """Copies the child's captured stdout to the runner's own (the pass's log), in chunks."""
    stdout.seek(0)
    sys.stdout.flush()
    target = getattr(sys.stdout, "buffer", None)
    if target is not None:
        shutil.copyfileobj(stdout, target)
        target.flush()
        return
    while chunk := stdout.read(64 * 1024):
        sys.stdout.write(chunk.decode("utf-8", errors="replace"))
    sys.stdout.flush()


def _watch(
    process: subprocess.Popen,
    timeout_s: float,
    memory_cap_bytes: int | None,
    cancel: threading.Event | None = None,
) -> tuple[str | None, int]:
    """Waits for the child, sampling its tree's memory every ``WATCHDOG_INTERVAL`` seconds; returns why it must be
    killed (``"cancelled"``, ``"timeout"``, ``"memory"``, or None when it exited by itself) and the peak sample."""
    try:
        root: psutil.Process | None = psutil.Process(process.pid)
    except psutil.Error:
        root = None
    deadline = time.monotonic() + timeout_s
    peak = 0
    while True:
        if cancel is not None and cancel.is_set():
            return "cancelled", peak
        rss = _tree_rss(root)
        peak = max(peak, rss)
        if memory_cap_bytes is not None and rss > memory_cap_bytes:
            return "memory", peak
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return "timeout", peak
        try:
            process.wait(timeout=min(WATCHDOG_INTERVAL, remaining))
            return None, peak
        except subprocess.TimeoutExpired:
            continue


def _run_child(
    pipeline: str,
    session_path: Path,
    output: str,
    timeout_s: float,
    child_args: Sequence[str] = (),
    memory_cap_bytes: int | None = None,
    cancel: threading.Event | None = None,
) -> _Outcome:
    """Runs the child and watches it: its exit code (None when it was killed over the timeout or the memory cap), the
    tail of its stderr, the version it reported as unsupported (only with exit code ``UNSUPPORTED_VERSION``), its
    wall time and its peak memory.

    Raises:
        Cancelled: If ``cancel`` was set; the child's tree is killed first.
    """
    command = [sys.executable, "-m", "qc_runner.child", *child_args, pipeline, str(session_path), output]
    env = {**os.environ, "MPLBACKEND": "Agg"}
    with tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdout:
        started = time.monotonic()
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=env,
            start_new_session=sys.platform != "win32",
        )
        try:
            killed, peak = _watch(process, timeout_s, memory_cap_bytes, cancel)
        except BaseException:
            _kill_tree(process)
            process.wait()
            raise
        code: int | None = process.returncode
        if killed is not None:
            code = None
            _kill_tree(process)
            process.wait()
            if killed == "cancelled":
                raise Cancelled(f"The QC process of {session_path} was cancelled.")
        else:
            if sys.platform != "win32":
                try:  # clear processes the pipeline left behind
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        seconds = time.monotonic() - started
        unsupported = _unsupported(stdout) if code == UNSUPPORTED_VERSION else None
        with _forward_lock:
            _forward(stdout)
        return _Outcome(code, _tail(stderr), unsupported, seconds, peak, stopped_for_memory=killed == "memory")


def _fresh_results(folder: Any, since: datetime.datetime | None) -> tuple[ResultsFile | None, str]:
    """Read the staged results, checking freshness for newly computed QC."""
    try:
        results = read_results(folder)
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"
    if since is not None and results.created < since - FRESHNESS_TOLERANCE:
        return None, f"the results in {folder} are from an earlier run ({results.created.isoformat()})"
    return results, ""


def _write_error(output: Any, message: str, traceback: str) -> None:
    """Writes ``output`` as a results folder with one ``error`` result, replacing any earlier results and assets."""
    result = Result(
        status=Status.ERROR,
        result=None,
        test_name=TEST,
        suite_name=SUITE,
        message=message,
        exception=QCProcessError(message),
        traceback=traceback or None,
    )
    write_results({GROUP: [result]}, output)


def process_session(
    row: SessionRow,
    *,
    pipeline: str,
    session_path: Path,
    output_root: str,
    timeout_s: float,
    child_args: Sequence[str] = (),
    memory_cap_bytes: int | None = None,
    cancel: threading.Event | None = None,
) -> Processed:
    """Runs a pipeline's QC on one session in a subprocess and returns the results it leaves.

    Runs ``python -m qc_runner.child <pipeline> <session_path> <temporary folder>/<asset_name>``, killing it
    (and, on POSIX, the processes it started) after ``timeout_s`` seconds, or as soon as their resident memory together
    exceeds ``memory_cap_bytes``. On Windows a kill reaches the direct child and the descendants still attached to it: a
    process the pipeline started and detached may outlive it. If it times out, goes over the memory cap, exits
    non-zero, or exits without writing fresh results, a results folder with one ``error`` result is written in their
    place. The pipeline writes ``results.json`` and ``assets/`` into a temporary local folder, which is then copied to
    ``<output_root>/<asset_name>`` and deleted.

    Args:
        row: The session.
        pipeline: Entry point name of the pipeline.
        session_path: Local folder of the raw session.
        output_root: Local path or URL (``s3://...``) the session's output folder is created under.
        timeout_s: Seconds the subprocess may run.
        child_args: Options of ``qc_runner.child`` put before the positional arguments, for example
            ``["--infer-version", "module:function", "--platform", "id"]``.
        memory_cap_bytes: Resident memory the subprocess and its own processes may use together (the sum of their
            RSS, so pages they share are counted once per process); None for no cap.
        cancel: Set by the caller to stop the session: its process tree is killed within ``WATCHDOG_INTERVAL``.

    Returns:
        The session, the URL of its results folder (``<output_root>/<asset_name>``) and the results read back from it;
        for a session whose inferred version is unsupported, that version, no results and no folder written.

    Raises:
        Cancelled: If ``cancel`` was set before the subprocess ended; nothing is written.
        ChildSetupError: If the subprocess could not set up (exit code 4); nothing is written.
        Exception: If the error results folder cannot be written or no results can be read back.
    """
    target = _as_path(output_root) / row.asset_name
    with temporary_folder() as temporary:
        folder = temporary / row.asset_name
        processed = _process_in(
            folder, row, str(target), pipeline, session_path, timeout_s, child_args, memory_cap_bytes, cancel
        )
        if processed.results is not None:
            publish_results(folder, target)
    return processed


def _process_in(
    folder: Path,
    row: SessionRow,
    location: str,
    pipeline: str,
    session_path: Path,
    timeout_s: float,
    child_args: Sequence[str],
    memory_cap_bytes: int | None,
    cancel: threading.Event | None,
) -> Processed:
    """:func:`process_session` with the results left in the local ``folder``; ``location`` is where they will go."""
    started = datetime.datetime.now(datetime.UTC)
    outcome = _run_child(pipeline, session_path, str(folder), timeout_s, child_args, memory_cap_bytes, cancel)
    code, stderr = outcome.code, outcome.stderr
    measured = {"seconds": outcome.seconds, "peak_rss_bytes": outcome.peak_rss_bytes}
    if outcome.unsupported is not None:
        return Processed(row=row, location=location, results=None, unsupported_version=outcome.unsupported, **measured)
    if code == RUNNER_SETUP_FAILED:
        reason = _last_line(stderr)
        raise ChildSetupError(f"The QC process could not set up: {reason or 'exit code 4'}")
    message = None
    if outcome.stopped_for_memory:
        message = f"The QC process was stopped at {memory_cap_bytes / GB:g} GB (its memory cap)."
    elif code is None:
        message = f"The QC process timed out after {timeout_s:g} s."
    elif code not in (0, IMPORTED_RESULTS_EXIT):
        reason = _last_line(stderr)
        message = f"The QC process failed with exit code {code}" + (f": {reason}" if reason else ".")
    else:
        results, reason = _fresh_results(folder, None if code == IMPORTED_RESULTS_EXIT else started)
        if results is not None:
            return Processed(row=row, location=location, results=results, **measured)
        message = f"The QC process exited with code 0 but wrote no results: {reason}"
    logger.warning("Session %s (%s): %s", row.session_id, pipeline, message)
    _write_error(folder, message, stderr)
    return Processed(
        row=row,
        location=location,
        results=read_results(folder),
        timed_out=code is None and not outcome.stopped_for_memory,
        stopped_for_memory=outcome.stopped_for_memory,
        **measured,
    )
