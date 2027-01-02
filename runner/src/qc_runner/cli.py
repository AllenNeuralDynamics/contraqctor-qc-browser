"""Command line entry point: ``qc-runner``.

``qc-runner run`` finds the platform's sessions (in the metadata database, or a session table), leaves out the
sessions already in the cache at ``<output>/cache``, runs the pipeline on each remaining one (writing ``results.json``
and ``assets/`` directly into ``<output>/<asset name>/``, the cache row's ``location`` being ``<asset name>``), and
appends the results to the cache every ``--batch-size`` sessions and at the end, so an interrupted pass loses at most
one batch of cache rows.
Up to ``--workers`` sessions run at once (default: the platform's ``workers``, else 1), each in its own QC subprocess
driven by a thread; a batch is the next ``--batch-size`` sessions to finish. Only the main thread appends to the cache,
compacts it, refreshes the run lock and writes the unsupported sidecar, so a session that is killed never leaves a
partial write. Each session may use ``--worker-memory-gb`` of resident memory (its QC process and the processes it
starts, sampled every second; default ``QC_RUNNER_WORKER_MEMORY_GB``, 1.25): over it the session is stopped, its
results folder holds an error result ``stopped at <cap> GB``, and it is a runner error (not cached, listed for
``--retry``) that does not count toward ``MAX_CONSECUTIVE_RUNNER_ERRORS`` (it says something of the session, not of
the runner). The cap is on the sum of the RSS of the session's processes, so pages they share count once per process.
Each session is logged as ``started <session_id>`` when a worker takes it on, and its result line ends with
``seconds=<wall time> peak_rss_mb=<peak memory>``.
When the pass stops early (the run lock lost, a cache write that fails, an interrupt or SIGTERM), the running
sessions' QC processes are killed (nothing is written for them) before the lock is released, and the pass exits 1
(an interrupt propagates).
If a cache append fails the pass stops, and the sessions of that batch (whose results folders were already written)
are not in the cache, so the next pass runs them again. Every append is followed by a compaction, so each table of
the cache is a single Parquet part after every batch and at the end of the pass (the parts it replaces are deleted 24
hours later, so a reader that is loading them is not cut short); a compaction that fails is logged and the pass stops,
with the appended results in the cache.

Before the pass, a probe object is written to and deleted from ``<output>/cache``, and the run lock
``<output>/cache/runner.lock`` is taken (and deleted at the end). If another pass holds the lock (its heartbeat is
newer than ``--lock-stale-after``), the pass does nothing and exits 0; an older lock is taken over. Under the lock, each
raw data mount is checked (its folder stat'ed and one entry listed): if one cannot be read, or is empty, the pass logs
``Raw data mount unavailable: ...``, processes nothing and exits 1, so no session is cached as a QC error for want of
its data. A session that ends in an error while its mount (or its own folder, other than one that does not exist)
cannot be read is a runner error that is neither cached nor recorded against the session (no back-off, no flag);
``MAX_CONSECUTIVE_MOUNT_ERRORS`` of them in a row stop the pass (exit 1). The heartbeat is refreshed
after each session and each batch, and the lock is released at the end. With ``--max-runtime``, no session is
started once that many hours have passed; the sessions already running finish, and the pass then appends what it
processed, compacts and exits. At the end,
the sessions that timed out or hit runner errors are listed for ``--retry``.

The platform of the pass is selected from the YAML registry (``--platforms`` or ``$QC_RUNNER_PLATFORMS_FILE``)
by ``--platform`` or ``--pipeline``, or defaults to the registry's only platform. An explicit ``--platform``
can also use the installed pipeline defaults when no YAML registry is provided. Deployment values are then applied
(``QC_RUNNER_OUTPUT``, ``QC_RUNNER_WORKERS``, ``QC_RUNNER_QUERY`` and so on, see :mod:`qc_runner.config`), exactly as
the service applies them. ``--pipeline`` defaults to the platform's pipeline, ``--output`` to its output
(``QC_RUNNER_OUTPUT`` when set) and ``--mount`` to its mount, so a bare ``qc-runner run`` in the service's container
runs and writes what the service's passes do. The sessions are found through the
platform's ``query`` hook (the metadata database, filtered by the platform's ``query_filter``, which ``--query`` or
``QC_RUNNER_QUERY`` replaces); with ``--session-table`` that table is read instead (the service's retry runs pass
one; for a platform without a ``version_column``, its ``version`` column, when present, gives the versions). Its
``supported_versions`` rules leave out the sessions acquired with a version the pipeline cannot read;
``--include-unsupported`` keeps them. A session with no known version is run; when the platform has a
``version_inference``, the QC child first infers its version from the session, and if that is unsupported it runs
nothing (no results folder, no cache row): the pass logs ``unsupported: <session_id> <version>`` and records it in
``<output>/cache/runner-unsupported.json``, whose versions later passes apply before leaving out unsupported sessions.
A pipeline with no platform runs every session.

Each runner error (memory stops included) is recorded with its time and reason in
``<output>/cache/runner-errors.json`` at the end of the pass, with its count of failed attempts. With ``--back-off``
(the service's automatic passes and Run now), a session is retried 15, 30, then 60 minutes after its 1st, 2nd and
3rd failure; after its 4th it is flagged and never retried automatically. Sessions in back-off or flagged are left out,
so a pass moves on to older sessions (see :mod:`qc_runner.runner_errors`). The ids of ``--retry-file`` (the
service's re-run queue) are held back like any other. A manual retry resets a session (flag cleared, attempts from 0):
the ids of ``--retry``, and in a run without ``--back-off`` those of ``--retry-file`` too (the service's Retry
buttons).

Exit codes: 0 when the pass ran (even if sessions failed QC or some sessions could not be processed, as long as at
least one session was processed or none was pending) or another pass holds the lock; 1 for a runner failure (unknown
pipeline, a failed metadata query, an unreadable session table, cache or unsupported sidecar, an output that cannot
be written, a raw data mount that cannot be read, a cache write that fails, ``MAX_CONSECUTIVE_RUNNER_ERRORS`` runner
errors or ``MAX_CONSECUTIVE_MOUNT_ERRORS`` mount errors in a row, or runner errors with no session processed in the
whole pass); 2 when no pipelines are installed.
"""

import argparse
import dataclasses
import datetime
import logging
import os
import signal
import sys
import threading
import time
from collections import Counter, deque
from collections.abc import Sequence
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

from contraqctor.qc.results import append_to_cache, compact_cache

from qc_runner.child import extra_pipelines
from qc_runner.config import QUERY, apply_env, load_config, parse_query
from qc_runner.discover import (
    TABLE_VERSION_COLUMN,
    SessionRow,
    mounted_sessions,
    pending_sessions,
    processed_session_ids,
    read_session_table,
)
from qc_runner.lock import LockLost, RunLock, probe, store_for
from qc_runner.pipeline_build import publish_pipeline_build
from qc_runner.pipelines import ENTRY_POINT_GROUP, Pipeline, find_pipelines
from qc_runner.platforms import ConfigError, Platform, filter_supported, load_platforms, platform_for
from qc_runner.process import GB, WATCHDOG_INTERVAL, Processed, process_session
from qc_runner.runner_errors import MAX_AUTO_RETRIES, held_back, read_runner_errors, record_runner_errors
from qc_runner.storage import local_cache
from qc_runner.unsupported import add_unsupported, read_unsupported, with_unsupported

logger = logging.getLogger("qc_runner.cli")
"""Named, not ``__name__``: the service runs this module as ``python -m qc_runner.cli`` (``__name__`` is then
``__main__``), and its log parser (:class:`qc_runner.service.runs.LogParser`) reads the ``qc_runner.cli`` lines."""

NO_PIPELINES = 2
RUNNER_FAILED = 1
MAX_CONSECUTIVE_RUNNER_ERRORS = 5
"""Runner errors in a row after which the pass stops (with exit code 1)."""
MAX_CONSECUTIVE_MOUNT_ERRORS = 5
"""Sessions in a row whose error came with an unreadable raw data mount, after which the pass stops (exit code 1)."""
MOUNT_UNAVAILABLE = "Raw data mount unavailable"
_clock = time.monotonic


def _mount(value: str) -> tuple[str, str]:
    """Parses ``s3://bucket/=/local/folder``."""
    prefix, sep, folder = value.partition("=")
    if not sep or not prefix.startswith("s3://") or not folder:
        raise argparse.ArgumentTypeError(f"expected 's3://bucket/=/local/folder', got {value!r}")
    return prefix, folder


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"expected a positive integer, got {value!r}")
    return number


def _positive_float(value: str) -> float:
    number = float(value)
    if not number > 0 or number == float("inf"):
        raise argparse.ArgumentTypeError(f"expected a positive number, got {value!r}")
    return number


def _query(value: str) -> dict:
    """A ``--query`` JSON object; the error says why it does not parse, never the value."""
    try:
        return parse_query(value, "--query")
    except ConfigError as error:
        raise argparse.ArgumentTypeError(str(error).removeprefix("--query: ")) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qc-runner", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    # No abbreviated options: the image's entrypoint fills in the options it does not see in full, so `--out x` would
    # otherwise be followed by the default --output and argparse would keep the default.
    commands.add_parser("pipelines", help="list the installed QC pipelines", allow_abbrev=False)
    run = commands.add_parser("run", help="run a pipeline's QC on the sessions that have none yet", allow_abbrev=False)
    run.add_argument(
        "--pipeline",
        help="entry point name of the pipeline to run (default: the pipeline of --platform, else of the registry's "
        "only platform)",
    )
    run.add_argument(
        "--session-table", help="URL or path of a session table (Parquet) to read instead of the platform's query"
    )
    run.add_argument(
        "--output", help="output root (s3:// URL or path; default: the platform's); the cache is <output>/cache"
    )
    run.add_argument(
        "--mount",
        type=_mount,
        action="append",
        default=[],
        metavar="s3://BUCKET/=FOLDER",
        help="local folder a raw bucket is mounted at; repeatable (default: the platform's mount)",
    )
    run.add_argument("--limit", type=int, help="process at most this many sessions (newest first)")
    run.add_argument("--retry", nargs="+", action="extend", default=[], metavar="ID", help="session_id to re-run")
    run.add_argument("--retry-only", action="store_true", help="process only explicitly requested retry sessions")
    run.add_argument(
        "--retry-file", metavar="PATH", help="file of session_ids to re-run, one per line (added to --retry)"
    )
    run.add_argument("--batch-size", type=_positive, default=10, help="sessions per cache append (default 10)")
    run.add_argument("--workers", type=_positive, help="sessions run at once (default: the platform's workers, else 1)")
    run.add_argument(
        "--worker-memory-gb",
        type=_positive_float,
        metavar="GB",
        help="resident memory one session may use before it is stopped (default: $QC_RUNNER_WORKER_MEMORY_GB, 1.25)",
    )
    run.add_argument(
        "--session-timeout", type=_positive_float, default=1800.0, help="seconds one session may run (default 1800)"
    )
    run.add_argument(
        "--max-runtime",
        type=_positive_float,
        metavar="HOURS",
        help="start no new session after this many hours, then append, compact and exit (default: no limit)",
    )
    run.add_argument(
        "--lock-stale-after",
        type=_positive_float,
        default=6.0,
        metavar="HOURS",
        help="take over a run lock whose heartbeat is older than this (default 6)",
    )
    run.add_argument("--dry-run", action="store_true", help="print the pending sessions and exit")
    run.add_argument("--platforms", metavar="YAML", help="platform registry (default: $QC_RUNNER_PLATFORMS_FILE)")
    run.add_argument("--platform", help="platform id in the registry or installed worker defaults")
    run.add_argument(
        "--query",
        type=_query,
        metavar="JSON",
        help=f"metadata-DB filter (a JSON object, passed verbatim) in place of the platform's (default: ${QUERY}, else "
        "the registry's query_filter)",
    )
    run.add_argument(
        "--back-off",
        action="store_true",
        help="leave out the sessions in runner-error back-off (15, 30, 60 minutes after their 1st, 2nd, 3rd failure) "
        "or flagged (4 failures); --retry ids are run anyway",
    )
    run.add_argument(
        "--include-unsupported",
        action="store_true",
        help="also run the sessions acquired with a version the platform's pipeline does not support",
    )
    return parser


def _no_pipelines() -> int:
    print(f"No pipelines installed (entry point group '{ENTRY_POINT_GROUP}').", file=sys.stderr)
    return NO_PIPELINES


def _pipelines() -> int:
    installed, broken = find_pipelines()
    for name in sorted(installed):
        print(name)
    for name in sorted(broken):
        print(f"{name} (broken: {broken[name]})")
    return 0 if installed else _no_pipelines()


def _select(name: str) -> Pipeline | int:
    """Returns the named pipeline, or an exit code after reporting why it cannot be used."""
    installed, broken = find_pipelines()
    installed.update(extra_pipelines())
    if name in installed:
        return installed[name]
    if name in broken:
        print(f"Pipeline '{name}' failed to load: {broken[name]}", file=sys.stderr)
        return RUNNER_FAILED
    if not installed:
        return _no_pipelines()
    print(f"Unknown pipeline '{name}'. Installed pipelines: {', '.join(sorted(installed))}.", file=sys.stderr)
    return RUNNER_FAILED


def _status(processed: Processed) -> str:
    """The worst status among a session's results (which an unsupported session does not have)."""
    summary = processed.results.summary
    for status in ("error", "failed", "warning"):
        if getattr(summary, status):
            return status
    return "passed"


def _summary(processed: Processed) -> str:
    summary = processed.results.summary
    return " ".join(f"{name}={getattr(summary, name)}" for name in ("passed", "failed", "warning", "skipped", "error"))


def _append(cache: str, batch: Sequence[Processed]) -> None:
    entries = [(item.results, item.row.session_id, item.row.asset_name, item.row.asset_name) for item in batch]
    with local_cache(cache, with_parts=False) as folder:
        stem = append_to_cache(folder, entries)
    logger.info("Appended %d sessions to the cache (part %s).", len(entries), stem)


def _platform(args: argparse.Namespace) -> Platform | None | int:
    """The platform of the pass (None when the pipeline has none), or an exit code after reporting a config error."""
    try:
        platforms = load_platforms(args.platforms, platform_id=args.platform)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    if args.platform:
        if args.platform not in platforms:
            print(f"Unknown platform '{args.platform}'. Configured platforms: {', '.join(platforms)}.", file=sys.stderr)
            return RUNNER_FAILED
        platform = platforms[args.platform]
    else:
        platform = platform_for(platforms, args.pipeline, args.session_table)
    if platform is None:
        if args.query is not None:
            logger.warning("--query is ignored: the pipeline has no platform, so its sessions are read from a table.")
        return None
    try:
        config = load_config()
    except ConfigError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    platform = apply_env(platform, config)
    if args.query is not None:
        platform = dataclasses.replace(platform, query_filter=args.query)
    return platform


def _supported(args: argparse.Namespace, platform: Platform | None, rows: list[SessionRow]) -> list[SessionRow]:
    """Leaves out the sessions with an unsupported version, unless ``--include-unsupported``."""
    if platform is None or args.include_unsupported:
        return rows
    kept, left_out = filter_supported(platform, rows)
    if left_out:
        versions = sorted({row.version or "no version" for row in left_out})
        logger.info(
            "Leaving out %d pending sessions acquired with a version %s does not support (%s); "
            "--include-unsupported runs them.",
            len(left_out),
            platform.name,
            ", ".join(versions),
        )
        retried = sorted(set(args.retry) & {row.session_id for row in left_out})
        if retried:
            logger.warning("Not retrying session(s) with an unsupported version: %s.", ", ".join(retried))
    return kept


def _selection(
    args: argparse.Namespace, table: list[SessionRow], cache: str, platform: Platform | None = None
) -> list[tuple[SessionRow, Path]] | int:
    """The sessions to process (pending ones under a mount, newest first, up to ``--limit``), or an exit code."""
    try:
        done = processed_session_ids(cache)
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    pending = mounted_sessions(
        _supported(args, platform, pending_sessions(table, done, retry=args.retry)), dict(args.mount)
    )
    pending = _not_held_back(args, pending, cache)
    if args.retry_only:
        requested = set(args.retry)
        pending = [(row, path) for row, path in pending if row.session_id in requested]
        unavailable = requested - {row.session_id for row, _ in pending}
        if unavailable:
            logger.error(
                "Requested sessions are unknown, unsupported, or not mounted: %s", ", ".join(sorted(unavailable))
            )
            return RUNNER_FAILED
    unmounted = (set(args.retry) & {row.session_id for row in table}) - {row.session_id for row, _ in pending}
    if unmounted:
        logger.warning("Cannot retry session(s) not under any mount: %s.", ", ".join(sorted(unmounted)))
    selected = pending if args.limit is None else pending[: max(args.limit, 0)]
    logger.info(
        "%d sessions pending (%d in the table, %d already processed); processing %d.",
        len(pending),
        len(table),
        len(done),
        len(selected),
    )
    if args.dry_run:
        print(f"{len(pending)} sessions pending; listing {len(selected)}.")
        for row, path in selected:
            date = row.date.date().isoformat() if row.date else "-"
            print(f"{row.session_id}\t{date}\t{row.asset_name}\t{path}")
    return selected


def _not_held_back(
    args: argparse.Namespace, pending: list[tuple[SessionRow, Path]], cache: str
) -> list[tuple[SessionRow, Path]]:
    """Leaves out, with ``--back-off``, the sessions in runner-error back-off or flagged (not those named by
    ``--retry``; those of ``--retry-file`` are held back too)."""
    if not args.back_off:
        return pending
    recorded = read_runner_errors(cache)
    held = held_back(recorded, datetime.datetime.now(datetime.UTC))
    held -= set(_manual_retries(args))
    kept = [(row, path) for row, path in pending if row.session_id not in held]
    if len(kept) < len(pending):
        flagged = sum(1 for row, _ in pending if row.session_id in held and recorded[row.session_id].flagged)
        logger.info(
            "Leaving out %d sessions with runner errors: %d in back-off, %d flagged after %d failures "
            "(retried only by hand).",
            len(pending) - len(kept),
            len(pending) - len(kept) - flagged,
            flagged,
            MAX_AUTO_RETRIES + 1,
        )
    return kept


def _manual_retries(args: argparse.Namespace) -> list[str]:
    """The sessions retried by hand, whose runner-error record is reset: the ``--retry`` ids, and without
    ``--back-off`` the ``--retry-file`` ones too."""
    return list(args.retry) if not args.back_off else list(getattr(args, "named_retry", args.retry))


def _read_retry_file(args: argparse.Namespace) -> int | None:
    """Adds the ids of ``--retry-file`` to ``--retry``; returns an exit code if the file cannot be read."""
    args.named_retry = list(args.retry)
    if not args.retry_file:
        return None
    try:
        text = Path(args.retry_file).read_text(encoding="utf-8")
    except OSError as error:
        print(f"Could not read the --retry-file {args.retry_file}: {error}", file=sys.stderr)
        return RUNNER_FAILED
    ids = [line.strip() for line in text.splitlines() if line.strip()]
    logger.info("Read %d session ids to re-run from %s.", len(ids), args.retry_file)
    args.retry = list(dict.fromkeys([*args.retry, *ids]))
    return None


def _default_pipeline(args: argparse.Namespace) -> int | None:
    """Fills in a missing ``--pipeline`` with the pipeline of ``--platform``, else of the registry's only platform
    (the one the service runs, so a bare ``qc-runner run`` in its container runs what the service runs); returns an
    exit code if there is none to take."""
    if args.pipeline:
        return None
    try:
        platforms = load_platforms(args.platforms, platform_id=args.platform)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    if args.platform:
        if args.platform not in platforms:
            print(f"Unknown platform '{args.platform}'. Configured platforms: {', '.join(platforms)}.", file=sys.stderr)
            return RUNNER_FAILED
        platform = platforms[args.platform]
    elif len(platforms) == 1:
        platform = next(iter(platforms.values()))
        args.platform = platform.id
    else:
        print(
            f"--pipeline or --platform required: the platform registry lists {len(platforms)} platforms "
            f"({', '.join(platforms)}).",
            file=sys.stderr,
        )
        return RUNNER_FAILED
    args.pipeline = platform.pipeline
    return None


def _folder_problem(folder: str | os.PathLike) -> str | None:
    """Why a mounted folder cannot be read (its stat, or the listing of one entry, fails, or it is empty), or None."""
    try:
        os.stat(folder)
        with os.scandir(folder) as entries:
            if next(entries, None) is None:
                return "it is empty (nothing mounted there?)"
    except OSError as error:
        return f"{type(error).__name__}: {error.strerror or error}"
    return None


def _mounts_unavailable(args: argparse.Namespace) -> int | None:
    """Checks, before a pass, that every raw data mount can be read; if one cannot, logs why and returns the exit
    code: the pass processes nothing, so no session is cached as a QC error for want of its data."""
    for prefix, folder in args.mount:
        problem = _folder_problem(folder)
        if problem is not None:
            logger.error(
                "%s: %s (the mount of %s) cannot be read: %s. No session is processed.",
                MOUNT_UNAVAILABLE,
                folder,
                prefix,
                problem,
            )
            return RUNNER_FAILED
    return None


def _run(args: argparse.Namespace) -> int:
    failed = _read_retry_file(args)
    if failed is not None:
        return failed
    if args.retry_only and not args.retry:
        logger.error("--retry-only requires at least one session ID in --retry or --retry-file.")
        return RUNNER_FAILED
    failed = _default_pipeline(args)
    if failed is not None:
        return failed
    pipeline = _select(args.pipeline)
    if isinstance(pipeline, int):
        return pipeline
    platform = _platform(args)
    if isinstance(platform, int):
        return platform
    if platform is not None:
        logger.info("Platform %s (%s).", platform.id, platform.name)
        # The platform's values with the environment's applied (QC_RUNNER_OUTPUT...), as the service passes them.
        args.output = args.output or platform.output
        if not args.mount:
            args.mount = list(platform.mounts.items())
    # A platform finds its sessions through its query (a metadata DB query needs no table); without one, the table
    # is read.
    needed = ("output", "session_table") if platform is None else ("output",)
    missing = ["--" + option.replace("_", "-") for option in needed if not getattr(args, option)]
    if missing:
        print(f"{' and '.join(missing)} required: no platform of the config gives it.", file=sys.stderr)
        return RUNNER_FAILED
    cache = args.output.rstrip("/\\") + "/cache"
    try:
        if platform is None:
            table = read_session_table(args.session_table)
        elif args.session_table:
            # A platform found in the metadata database has no version column: a table given to it (the service's
            # retry tables) carries the metadata versions in TABLE_VERSION_COLUMN, read when the table has it.
            table = read_session_table(
                dataclasses.replace(
                    platform,
                    session_table=args.session_table,
                    version_column=platform.version_column or TABLE_VERSION_COLUMN,
                ),
                version_required=platform.version_column is not None,
            )
        else:
            table = platform.read_sessions()
        if platform is not None:
            table = with_unsupported(table, read_unsupported(cache))
    except RuntimeError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    if args.dry_run:
        selected = _selection(args, table, cache, platform)
        return selected if isinstance(selected, int) else 0

    store = store_for(cache)
    try:
        probe(store)
    except Exception as error:
        print(
            f"Cannot write to the cache folder {cache} ({type(error).__name__}: {error}). "
            "Check the --output location and the credentials (AWS permissions on the output prefix).",
            file=sys.stderr,
        )
        return RUNNER_FAILED
    lock = RunLock(store, datetime.timedelta(hours=args.lock_stale_after))
    try:
        if not lock.acquire():
            return 0
    except Exception:
        logger.exception("Could not take the run lock in %s.", cache)
        return RUNNER_FAILED
    cancel = threading.Event()
    previous = _on_sigterm(cancel)
    try:
        # Checked under the lock, so a pass that another one holds off is skipped, not failed.
        failed = _mounts_unavailable(args)
        if failed is not None:
            return failed
        # The pending sessions are read under the lock, after any earlier pass has finished appending.
        selected = _selection(args, table, cache, platform)
        if isinstance(selected, int):
            return selected
        failed = _resources(args, platform)
        if failed is not None:
            return failed
        return _pass(args, selected, cache, lock, platform, cancel)
    finally:
        try:
            lock.release()
        except Exception:
            logger.exception("Could not release the run lock in %s.", cache)
        # Restored only after the release: a SIGTERM during it must not end the process with the lock held.
        if previous is not None:
            signal.signal(signal.SIGTERM, previous)


class _OnSigterm:
    """The SIGTERM handler of a pass: sets the pass's cancel event, so it stops its sessions and releases the lock."""

    def __init__(self, cancel: threading.Event):
        self.cancel = cancel

    def __call__(self, signum, frame) -> None:
        self.cancel.set()


def _on_sigterm(cancel: threading.Event):
    """Installs :class:`_OnSigterm`; returns the previous handler, or None if it cannot be installed (not the main
    thread). On Windows a SIGTERM is only seen when raised in the process (``TerminateProcess`` is not a signal)."""
    try:
        return signal.signal(signal.SIGTERM, _OnSigterm(cancel))
    except (ValueError, OSError):
        return None


def _shutdown(pool: ThreadPoolExecutor, futures: Sequence[Future]) -> None:
    """Waits for every session (and so for its QC process) to end, even through repeated interrupts: the run lock
    must not be released while a session process runs.

    It waits on the futures, not the threads: an interrupt during ``Thread.join`` marks a still-running thread as
    stopped (bpo-45274), after which a repeated ``shutdown(wait=True)`` would return at once.
    """
    pool.shutdown(wait=False, cancel_futures=True)
    # A future cancelled before it started is never notified to wait()'s waiters (its state is CANCELLED, not
    # CANCELLED_AND_NOTIFIED), so waiting on it would never return: only the others are waited on.
    started = [future for future in futures if not future.cancelled()]
    while True:
        try:
            wait(started)
            break
        except KeyboardInterrupt:
            logger.warning("Waiting for the running sessions to be stopped before releasing the run lock.")
    pool.shutdown(wait=True)


def _refresh(lock: RunLock, cache: str) -> bool:
    """Refreshes the lock's heartbeat; returns False if another pass took the lock over (the pass must stop).

    A heartbeat that cannot be written is logged and the pass goes on: the next refresh tries again.
    """
    try:
        lock.refresh()
    except LockLost as error:
        logger.error("%s Stopping the pass.", error)
        return False
    except Exception:
        logger.exception("Could not refresh the heartbeat of the run lock in %s.", cache)
    return True


def _child_args(args: argparse.Namespace, platform: Platform | None, row: SessionRow) -> list[str]:
    """The child's version inference options, for a session of unknown version on a platform that infers versions."""
    if platform is None or not platform.version_inference or row.version is not None or args.include_unsupported:
        return []
    options = ["--infer-version", platform.version_inference, "--platform", platform.id]
    return options + (["--platforms", str(Path(args.platforms).resolve())] if args.platforms else [])


def _record_unsupported(cache: str, found: dict[str, str]) -> None:
    """Records the sessions found unsupported in the sidecar; a failure is logged (they are inferred again)."""
    try:
        add_unsupported(cache, found)
    except Exception:
        logger.exception("Could not record %d unsupported sessions in %s.", len(found), cache)


def _record_runner_errors(cache: str, errors: dict[str, str], processed: list[str], reset: list[str]) -> None:
    """Records the runner errors (and forgets those of the processed sessions, and resets the manual retries) in the
    sidecar; a failure is logged (those sessions are then retried at the next pass)."""
    try:
        record_runner_errors(cache, errors, datetime.datetime.now(datetime.UTC), processed, reset)
    except Exception:
        logger.exception("Could not record %d runner errors in %s.", len(errors), cache)


def _resources(args: argparse.Namespace, platform: Platform | None) -> int | None:
    """Fills in the default ``--workers`` and ``--worker-memory-gb``; returns an exit code if the config is invalid."""
    if args.workers is None:
        args.workers = platform.workers if platform is not None else 1
    if args.worker_memory_gb is None:
        try:
            args.worker_memory_gb = load_config().worker_memory_gb
        except ConfigError as error:
            print(error, file=sys.stderr)
            return RUNNER_FAILED
    return None


def _measures(processed: Processed) -> str:
    return f"seconds={processed.seconds:.1f} peak_rss_mb={processed.peak_rss_bytes // 2**20}"


class _Pass:
    """The state of a pass: what was processed, the batch being filled, and why the pass stops starting sessions."""

    def __init__(self, args: argparse.Namespace, cache: str, lock: RunLock, platform: Platform | None):
        self.args = args
        self.cache = cache
        self.lock = lock
        self.platform_to_publish = platform
        self.statuses: Counter[str] = Counter()
        self.runner_errors: list[str] = []
        self.memory_stopped: list[str] = []
        self.timed_out: list[str] = []
        self.unsupported: dict[str, str] = {}
        self.errors_found: dict[str, str] = {}
        """The pass's runner errors (session_id to reason), recorded in the runner-errors sidecar at its end."""
        self.processed_ids: list[str] = []
        """The sessions appended to the cache, forgotten from the runner-errors sidecar at the end."""
        self.consecutive_errors = 0
        self.consecutive_mount_errors = 0
        """Sessions in a row whose error came with an unreadable raw data mount (see :meth:`_mount_problem`)."""
        self.mounts = [Path(folder) for _, folder in args.mount]
        self.stopped: str | None = None
        self.batch: list[Processed] = []
        self.found: dict[str, str] = {}
        self.in_batch = 0

    def handle(self, row: SessionRow, future: Future, path: Path | None = None) -> bool:
        """Takes in a finished session (``path`` its raw data folder); returns False if the pass must stop now (the
        run lock was lost)."""
        self.in_batch += 1
        try:
            processed: Processed = future.result()
        except Exception:
            problem = self._mount_problem(path)
            if problem is not None:
                return self._mount_error(row, problem)
            self.consecutive_mount_errors = 0
            logger.exception("%s runner-error: could not process the session; left out of the cache.", row.session_id)
            self.errors_found[row.session_id] = "could not process the session"
            return self._runner_error(row)
        if processed.stopped_for_memory:
            logger.error(
                "%s runner-error: stopped at %g GB; its error results are not cached. %s",
                row.session_id,
                self.args.worker_memory_gb,
                _measures(processed),
            )
            # A property of the session, not of the runner: no change to the count of runner errors in a row.
            self.errors_found[row.session_id] = f"stopped at {self.args.worker_memory_gb:g} GB"
            self.runner_errors.append(row.session_id)
            self.memory_stopped.append(row.session_id)
            return _refresh(self.lock, self.cache)
        self.consecutive_errors = 0
        status = _status(processed) if processed.results is not None else None
        if status == "error" and (problem := self._mount_problem(path)) is not None:
            return self._mount_error(row, problem)
        self.consecutive_mount_errors = 0
        if processed.unsupported_version is not None:
            self.found[row.session_id] = processed.unsupported_version
            logger.info("unsupported: %s %s %s", row.session_id, processed.unsupported_version, _measures(processed))
            return _refresh(self.lock, self.cache)
        if processed.timed_out:
            self.timed_out.append(row.session_id)
        status = _status(processed)
        self.statuses[status] += 1
        logger.info("%s %s %s %s", row.session_id, status, _summary(processed), _measures(processed))
        self.batch.append(processed)
        return _refresh(self.lock, self.cache)

    def _mount_problem(self, path: Path | None) -> str | None:
        """Why the raw data of a session that ended in an error cannot be read from its mount (the mount's folder or
        the session's own, other than a session folder that does not exist), or None: then the error is the
        session's."""
        if path is None:
            return None
        root = next((mount for mount in self.mounts if path == mount or mount in path.parents), None)
        if root is not None and (problem := _folder_problem(root)) is not None:
            return problem
        try:
            with os.scandir(path) as entries:
                next(entries, None)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError as error:
            return f"{type(error).__name__}: {error.strerror or error}"
        return None

    def _mount_error(self, row: SessionRow, problem: str) -> bool:
        """A session whose error came with an unreadable raw data mount: not cached and not recorded against the
        session (no back-off, no flag), as the next pass with the mount back runs it as usual. After
        ``MAX_CONSECUTIVE_MOUNT_ERRORS`` in a row the pass stops."""
        self.runner_errors.append(row.session_id)
        self.consecutive_mount_errors += 1
        logger.error("%s runner-error: raw data unreadable (%s); left out of the cache.", row.session_id, problem)
        if self.consecutive_mount_errors >= MAX_CONSECUTIVE_MOUNT_ERRORS and self.stopped is None:
            self.stopped = "raw-mount"
            logger.error(
                "%s: %d sessions in a row could not read their raw data; stopping the pass.",
                MOUNT_UNAVAILABLE,
                self.consecutive_mount_errors,
            )
        return _refresh(self.lock, self.cache)

    def _runner_error(self, row: SessionRow) -> bool:
        self.runner_errors.append(row.session_id)
        self.consecutive_errors += 1
        if not _refresh(self.lock, self.cache):
            return False
        if self.consecutive_errors >= MAX_CONSECUTIVE_RUNNER_ERRORS and self.stopped is None:
            self.stopped = "runner-errors"
            logger.error("%d runner errors in a row; stopping the pass.", self.consecutive_errors)
        return True

    def flush(self) -> bool:
        """Records the batch's unsupported sessions, appends the batch and compacts; returns False if the pass must
        stop (a cache write failed or the run lock was lost)."""
        if self.found:
            _record_unsupported(self.cache, self.found)
            self.unsupported.update(self.found)
        batch, self.batch, self.found, self.in_batch = self.batch, [], {}, 0
        if batch:
            try:
                _append(self.cache, batch)
            except Exception:
                # The sessions of this batch are left out of the cache, so the next pass runs them again.
                logger.exception("Could not append %d sessions to the cache %s; stopping.", len(batch), self.cache)
                return False
            self.processed_ids += [item.row.session_id for item in batch]
            if self.platform_to_publish is not None:
                try:
                    publish_pipeline_build(self.cache, self.platform_to_publish)
                except Exception:
                    logger.warning("Could not publish the pipeline build to %s.", self.cache, exc_info=True)
                else:
                    self.platform_to_publish = None
            try:
                with local_cache(self.cache, with_parts=True) as folder:
                    compact_cache(folder)
            except Exception:
                logger.exception("Could not compact the cache %s.", self.cache)
                return False
        return _refresh(self.lock, self.cache)


def _pass(
    args: argparse.Namespace,
    selected: list[tuple[SessionRow, Path]],
    cache: str,
    lock: RunLock,
    platform: Platform | None = None,
    cancel: threading.Event | None = None,
) -> int:
    """Processes the selected sessions, up to ``--workers`` at once, appending (and compacting) every batch; returns
    the exit code.

    Worker threads only run sessions (each a QC subprocess); this thread starts them, takes in each one that finishes
    (in the order they were started when several finish together), and is the only one to write the cache, the
    unsupported sidecar and the lock. When the pass stops early (the lock lost, a cache write that fails, ``cancel``
    set by SIGTERM, or an exception such as an interrupt), ``cancel`` is set so the running sessions' QC processes are
    killed, nothing more is written, and this returns (or raises) only once they are gone.
    """
    cancel = cancel if cancel is not None else threading.Event()
    deadline = None if args.max_runtime is None else _clock() + args.max_runtime * 3600
    memory_cap = int(args.worker_memory_gb * GB)
    state = _Pass(args, cache, lock, platform)
    queue = deque(enumerate(selected))
    running: dict[Future, tuple[int, SessionRow, Path]] = {}
    submitted: list[Future] = []
    pool = ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix="qc-session")
    completed = False
    try:
        while (queue or running) and not cancel.is_set():
            while queue and len(running) < args.workers and state.stopped is None:
                if deadline is not None and _clock() >= deadline:
                    state.stopped = "max-runtime"
                    logger.warning(
                        "--max-runtime of %g h reached: starting no new session (%d not started).",
                        args.max_runtime,
                        len(queue),
                    )
                    break
                order, (row, path) = queue.popleft()
                # A worker is free (fewer than --workers are running), so the session starts now; the service's
                # status page shows what each worker runs from these lines.
                logger.info("started %s", row.session_id)
                future = pool.submit(
                    process_session,
                    row,
                    pipeline=args.pipeline,
                    session_path=path,
                    output_root=args.output,
                    timeout_s=args.session_timeout,
                    child_args=_child_args(args, platform, row),
                    memory_cap_bytes=memory_cap,
                    cancel=cancel,
                )
                running[future] = (order, row, path)
                submitted.append(future)
            if not running:
                break
            done, _ = wait(running, timeout=WATCHDOG_INTERVAL, return_when=FIRST_COMPLETED)
            if cancel.is_set():
                break
            for future in sorted(done, key=lambda item: running[item][0]):
                _, row, path = running.pop(future)
                if not state.handle(row, future, path):
                    return RUNNER_FAILED
                if state.in_batch >= args.batch_size and not state.flush():
                    return RUNNER_FAILED
        if cancel.is_set():
            logger.error(
                "Stopping the pass: SIGTERM received. The %d running sessions were stopped; nothing more is written.",
                len(running),
            )
            return RUNNER_FAILED
        if state.in_batch and not state.flush():
            return RUNNER_FAILED
        completed = True
    finally:
        if not completed:
            cancel.set()
        _shutdown(pool, submitted)
    _record_runner_errors(cache, dict(state.errors_found), state.processed_ids, _manual_retries(args))
    return _report(state)


def _report(state: _Pass) -> int:
    """Logs the outcome of the pass; returns its exit code."""
    statuses, runner_errors, timed_out, unsupported = (
        state.statuses,
        state.runner_errors,
        state.timed_out,
        state.unsupported,
    )
    counts = ", ".join(f"{count} {status}" for status, count in sorted(statuses.items())) or "none"
    logger.info("%d sessions processed (%s); %d runner errors.", statuses.total(), counts, len(runner_errors))
    if unsupported:
        logger.info(
            "%d sessions left out: their inferred version is unsupported (%s).",
            len(unsupported),
            ", ".join(sorted(set(unsupported.values()))),
        )
    if timed_out:
        logger.warning("Sessions that timed out (cached as errors): %s.", " ".join(timed_out))
    if runner_errors:
        logger.warning("Sessions with runner errors (not cached): %s.", " ".join(runner_errors))
    if timed_out or runner_errors:
        logger.warning("To run them again: --retry %s", " ".join(timed_out + runner_errors))
    if state.stopped in ("runner-errors", "raw-mount"):
        return RUNNER_FAILED
    if set(runner_errors) - set(state.memory_stopped) and not statuses.total() and not unsupported:
        logger.error("No session could be processed in the whole pass; the runner itself is failing.")
        return RUNNER_FAILED
    return 0


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    args = _parser().parse_args(argv)
    if args.command == "pipelines":
        return _pipelines()
    return _run(args)


if __name__ == "__main__":
    sys.exit(main())
