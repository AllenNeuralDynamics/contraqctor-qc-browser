"""Running one session's QC in a subprocess with a timeout.

Whatever the pipeline does (raise, exit, hang or write nothing), the session ends up with a results folder,
``<output>/<asset name>/`` holding ``results.json`` and ``assets/``: when the subprocess does not leave fresh results,
the runner writes one holding a single ``error`` result (group ``"runner"``) with the reason and the tail of the
subprocess's stderr. The one exception is a session whose inferred version the platform does not support (the child
exits with code 3 and prints ``QC-RUNNER-UNSUPPORTED <version>``): nothing is written for it. Only a failure to write
or read that folder itself (for example the output bucket being unreachable) raises.
"""

import datetime
import logging
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from contraqctor.qc.base import Result, Status
from contraqctor.qc.results import ResultsFile, read_results, write_results

from qc_runner.child import RUNNER_SETUP_FAILED, UNSUPPORTED_MARKER, UNSUPPORTED_VERSION
from qc_runner.discover import SessionRow, _as_path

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


class QCProcessError(Exception):
    """Why a session's QC subprocess left no results; recorded as the error of the runner's ``error`` result."""


class ChildSetupError(RuntimeError):
    """The QC subprocess could not set up (exit code 4): a runner error, nothing is written for the session."""


@dataclass
class Processed:
    """A processed session: its row, the URL of its results folder (``<output>/<asset name>``), the results read
    from it, and whether its QC process timed out.

    For a session whose inferred version the platform does not support, ``unsupported_version`` is that version,
    ``results`` is None and no results folder was written."""

    row: SessionRow
    location: str
    results: ResultsFile | None
    timed_out: bool = False
    unsupported_version: str | None = None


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


def _kill_tree(process: subprocess.Popen) -> None:
    """Kills the subprocess and, on POSIX, every process in its session (pipelines may start their own)."""
    if sys.platform == "win32":
        process.kill()
        return
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        process.kill()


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


def _run_child(
    pipeline: str, session_path: Path, output: str, timeout_s: float, child_args: Sequence[str] = ()
) -> tuple[int | None, str, str | None]:
    """Runs the child; returns its exit code (None when it timed out and was killed), the tail of its stderr, and the
    version it reported as unsupported (only with exit code ``UNSUPPORTED_VERSION``)."""
    command = [sys.executable, "-m", "qc_runner.child", *child_args, pipeline, str(session_path), output]
    env = {**os.environ, "MPLBACKEND": "Agg"}
    with tempfile.TemporaryFile() as stderr, tempfile.TemporaryFile() as stdout:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=stderr,
            env=env,
            start_new_session=sys.platform != "win32",
        )
        try:
            code: int | None = process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            code = None
            _kill_tree(process)
            process.wait()
        else:
            if sys.platform != "win32":
                try:  # clear processes the pipeline left behind
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        unsupported = _unsupported(stdout) if code == UNSUPPORTED_VERSION else None
        _forward(stdout)
        return code, _tail(stderr), unsupported


def _fresh_results(folder: Any, since: datetime.datetime) -> tuple[ResultsFile | None, str]:
    """Returns the results in ``folder`` if written at or after ``since`` (less ``FRESHNESS_TOLERANCE``), else None
    and why."""
    try:
        results = read_results(folder)
    except Exception as error:
        return None, f"{type(error).__name__}: {error}"
    if results.created < since - FRESHNESS_TOLERANCE:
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
) -> Processed:
    """Runs a pipeline's QC on one session in a subprocess and returns the results it leaves.

    Runs ``python -m qc_runner.child <pipeline> <session_path> <output_root>/<asset_name>``, killing it (and, on POSIX,
    the processes it started) after ``timeout_s`` seconds. On Windows a timeout kills only the direct child: processes
    the pipeline started itself may outlive it. If it times out, exits non-zero, or exits without writing
    fresh results, a results folder with one ``error`` result is written in their place. The pipeline writes
    ``results.json`` and ``assets/`` directly into ``<output_root>/<asset_name>``.

    Args:
        row: The session.
        pipeline: Entry point name of the pipeline.
        session_path: Local folder of the raw session.
        output_root: Local path or URL (``s3://...``) the session's output folder is created under.
        timeout_s: Seconds the subprocess may run.
        child_args: Options of ``qc_runner.child`` put before the positional arguments, for example
            ``["--infer-version", "module:function", "--platform", "id"]``.

    Returns:
        The session, the URL of its results folder (``<output_root>/<asset_name>``) and the results read back from it;
        for a session whose inferred version is unsupported, that version, no results and no folder written.

    Raises:
        ChildSetupError: If the subprocess could not set up (exit code 4); nothing is written.
        Exception: If the error results folder cannot be written or no results can be read back.
    """
    folder = _as_path(output_root) / row.asset_name
    started = datetime.datetime.now(datetime.UTC)
    code, stderr, unsupported = _run_child(pipeline, session_path, str(folder), timeout_s, child_args)
    if unsupported is not None:
        return Processed(row=row, location=str(folder), results=None, unsupported_version=unsupported)
    if code == RUNNER_SETUP_FAILED:
        reason = _last_line(stderr)
        raise ChildSetupError(f"The QC process could not set up: {reason or 'exit code 4'}")
    message = None
    if code is None:
        message = f"The QC process timed out after {timeout_s:g} s."
    elif code != 0:
        reason = _last_line(stderr)
        message = f"The QC process failed with exit code {code}" + (f": {reason}" if reason else ".")
    else:
        results, reason = _fresh_results(folder, started)
        if results is not None:
            return Processed(row=row, location=str(folder), results=results)
        message = f"The QC process exited with code 0 but wrote no results: {reason}"
    logger.warning("Session %s (%s): %s", row.session_id, pipeline, message)
    _write_error(folder, message, stderr)
    return Processed(row=row, location=str(folder), results=read_results(folder), timed_out=code is None)
