"""Command line entry point: ``qc-runner``.

``qc-runner run`` finds the platform's sessions (in the metadata database, or a session table), leaves out the
sessions already in the cache at ``<output>/cache``, runs the pipeline on each remaining one (writing ``results.json``
and ``assets/`` directly into ``<output>/<asset name>/``, the cache row's ``location`` being ``<asset name>``), and
appends the results to the cache every ``--batch-size`` sessions and at the end, so an interrupted pass loses at most
one batch of cache rows.
If a cache append fails the pass stops, and the sessions of that batch (whose results folders were already written)
are not in the cache, so the next pass runs them again. After each append, and at the end, the cache is compacted
when a table has more than ``--compact-parts`` parts.

Before the pass, a probe object is written to and deleted from ``<output>/cache``, and the run lock
``<output>/cache/runner.lock`` is taken. If another pass holds the lock (its heartbeat is newer than
``--lock-stale-after``), the pass does nothing and exits 0; an older lock is taken over. The heartbeat is refreshed
after each session and each batch, and the lock is released at the end. With ``--max-runtime``, no session is
started once that many hours have passed; the pass then appends what it processed, compacts and exits. At the end,
the sessions that timed out or hit runner errors are listed for ``--retry``.

The platform of the pass is the entry of the platform registry (``--platforms``, else ``$QC_RUNNER_PLATFORMS_FILE``,
else the packaged ``platforms.yaml``) named by ``--platform``, or the one whose pipeline is ``--pipeline``, with the
deployment values of the environment applied (``QC_RUNNER_<PLATFORM>_OUTPUT`` and so on, see :mod:`qc_runner.config`).
``--output`` defaults to the platform's. The sessions are found through the platform's ``query`` hook; with
``--session-table`` that table is read instead (the service's retry runs pass one). Its ``supported_versions`` rules
leave out the sessions acquired with a version the pipeline cannot read; ``--include-unsupported`` keeps them. A
session with no known version is run; when the platform has a ``version_inference``, the QC child first infers its
version from the session, and if that is unsupported it runs nothing (no results folder, no cache row): the pass
logs ``unsupported: <session_id> <version>`` and records it in ``<output>/cache/runner-unsupported.json``, whose
versions later passes apply before leaving out unsupported sessions. A pipeline with no platform runs every session.

Exit codes: 0 when the pass ran (even if sessions failed QC or some sessions could not be processed, as long as at
least one session was processed or none was pending) or another pass holds the lock; 1 for a runner failure (unknown
pipeline, a failed metadata query, an unreadable session table, cache or unsupported sidecar, an output that cannot
be written, a cache write that fails, ``MAX_CONSECUTIVE_RUNNER_ERRORS`` runner errors in a row, or runner errors with
no session processed in the whole pass); 2 when no pipelines are installed.
"""

import argparse
import dataclasses
import datetime
import logging
import sys
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

from contraqctor.qc.results import append_to_cache, compact_cache, read_manifest

from qc_runner.child import extra_pipelines
from qc_runner.config import apply_env, load_config, platform_env
from qc_runner.discover import (
    SessionRow,
    mounted_sessions,
    pending_sessions,
    processed_session_ids,
    read_session_table,
)
from qc_runner.lock import LockLost, RunLock, probe, store_for
from qc_runner.pipelines import ENTRY_POINT_GROUP, Pipeline, find_pipelines
from qc_runner.platforms import ConfigError, Platform, filter_supported, load_platforms, platform_for
from qc_runner.process import Processed, process_session
from qc_runner.unsupported import add_unsupported, read_unsupported, with_unsupported

logger = logging.getLogger(__name__)

NO_PIPELINES = 2
RUNNER_FAILED = 1
MAX_CONSECUTIVE_RUNNER_ERRORS = 5
"""Runner errors in a row after which the pass stops (with exit code 1)."""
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


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="qc-runner", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter, allow_abbrev=False
    )
    commands = parser.add_subparsers(dest="command", required=True)
    # No abbreviated options: the image's entrypoint fills in the options it does not see in full, so `--out x` would
    # otherwise be followed by the default --output and argparse would keep the default.
    commands.add_parser("pipelines", help="list the installed QC pipelines", allow_abbrev=False)
    run = commands.add_parser("run", help="run a pipeline's QC on the sessions that have none yet", allow_abbrev=False)
    run.add_argument("--pipeline", required=True, help="entry point name of the pipeline to run")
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
        help="local folder a raw bucket is mounted at; repeatable",
    )
    run.add_argument("--limit", type=int, help="process at most this many sessions (newest first)")
    run.add_argument("--retry", nargs="+", action="extend", default=[], metavar="ID", help="session_id to re-run")
    run.add_argument(
        "--retry-file", metavar="PATH", help="file of session_ids to re-run, one per line (added to --retry)"
    )
    run.add_argument("--batch-size", type=_positive, default=10, help="sessions per cache append (default 10)")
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
    run.add_argument(
        "--compact-parts", type=int, default=50, help="compact the cache when a table has more parts (default 50)"
    )
    run.add_argument("--dry-run", action="store_true", help="print the pending sessions and exit")
    run.add_argument(
        "--platforms", metavar="YAML", help="platform registry (default: $QC_RUNNER_PLATFORMS_FILE or the packaged one)"
    )
    run.add_argument("--platform", help="id of the platform in the config (default: the one with this --pipeline)")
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
    stem = append_to_cache(cache, entries)
    logger.info("Appended %d sessions to the cache (part %s).", len(entries), stem)


def _compact_if_needed(cache: str, limit: int) -> None:
    parts = max(len(parts) for parts in read_manifest(cache)["tables"].values())
    if parts > limit:
        logger.info("Compacting the cache: a table has %d parts (more than %d).", parts, limit)
        compact_cache(cache)


def _platform(args: argparse.Namespace) -> Platform | None | int:
    """The platform of the pass (None when the pipeline has none), or an exit code after reporting a config error."""
    try:
        platforms = load_platforms(args.platforms)
    except ConfigError as error:
        if args.platforms or args.platform:
            print(error, file=sys.stderr)
            return RUNNER_FAILED
        logger.warning("%s; running every session.", error)
        return None
    if args.platform:
        if args.platform not in platforms:
            print(f"Unknown platform '{args.platform}'. Configured platforms: {', '.join(platforms)}.", file=sys.stderr)
            return RUNNER_FAILED
        platform = platforms[args.platform]
    else:
        platform = platform_for(platforms, args.pipeline, args.session_table)
    if platform is None:
        return None
    try:
        config = load_config()
        values = config.per_platform.get(platform.id) or platform_env(platform.id)
    except ConfigError as error:
        print(error, file=sys.stderr)
        return RUNNER_FAILED
    return apply_env(platform, values)


def _supported(args: argparse.Namespace, platform: Platform | None, rows: list[SessionRow]) -> list[SessionRow]:
    """Leaves out the sessions with an unsupported version, unless ``--include-unsupported``."""
    if platform is None or args.include_unsupported:
        return rows
    kept, left_out = filter_supported(platform, rows)
    if left_out:
        versions = sorted({row.version or "-" for row in left_out})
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


def _read_retry_file(args: argparse.Namespace) -> int | None:
    """Adds the ids of ``--retry-file`` to ``--retry``; returns an exit code if the file cannot be read."""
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


def _run(args: argparse.Namespace) -> int:
    failed = _read_retry_file(args)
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
        args.output = args.output or platform.output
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
            table = read_session_table(dataclasses.replace(platform, session_table=args.session_table))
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
    try:
        # The pending sessions are read under the lock, after any earlier pass has finished appending.
        selected = _selection(args, table, cache, platform)
        if isinstance(selected, int):
            return selected
        return _pass(args, selected, cache, lock, platform)
    finally:
        try:
            lock.release()
        except Exception:
            logger.exception("Could not release the run lock in %s.", cache)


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


def _pass(
    args: argparse.Namespace,
    selected: list[tuple[SessionRow, Path]],
    cache: str,
    lock: RunLock,
    platform: Platform | None = None,
) -> int:
    """Processes the selected sessions, appending (and compacting) every batch; returns the exit code."""
    deadline = None if args.max_runtime is None else _clock() + args.max_runtime * 3600
    statuses: Counter[str] = Counter()
    runner_errors: list[str] = []
    timed_out: list[str] = []
    unsupported: dict[str, str] = {}
    consecutive_errors = 0
    stopped = None
    for start in range(0, len(selected), args.batch_size):
        batch: list[Processed] = []
        found: dict[str, str] = {}
        for row, path in selected[start : start + args.batch_size]:
            if deadline is not None and _clock() >= deadline:
                stopped = "max-runtime"
                logger.warning(
                    "--max-runtime of %g h reached: starting no new session (%d not started).",
                    args.max_runtime,
                    len(selected) - statuses.total() - len(runner_errors) - len(unsupported),
                )
                break
            try:
                processed = process_session(
                    row,
                    pipeline=args.pipeline,
                    session_path=path,
                    output_root=args.output,
                    timeout_s=args.session_timeout,
                    child_args=_child_args(args, platform, row),
                )
            except Exception:
                logger.exception(
                    "%s runner-error: could not process the session; left out of the cache.", row.session_id
                )
                runner_errors.append(row.session_id)
                consecutive_errors += 1
                if not _refresh(lock, cache):
                    return RUNNER_FAILED
                if consecutive_errors >= MAX_CONSECUTIVE_RUNNER_ERRORS:
                    stopped = "runner-errors"
                    logger.error("%d runner errors in a row; stopping the pass.", consecutive_errors)
                    break
                continue
            consecutive_errors = 0
            if processed.unsupported_version is not None:
                found[row.session_id] = processed.unsupported_version
                logger.info("unsupported: %s %s", row.session_id, processed.unsupported_version)
                if not _refresh(lock, cache):
                    _record_unsupported(cache, found)
                    return RUNNER_FAILED
                continue
            if processed.timed_out:
                timed_out.append(row.session_id)
            status = _status(processed)
            statuses[status] += 1
            logger.info("%s %s %s", row.session_id, status, _summary(processed))
            batch.append(processed)
            if not _refresh(lock, cache):
                return RUNNER_FAILED
        if found:
            _record_unsupported(cache, found)
            unsupported.update(found)
        if batch:
            try:
                _append(cache, batch)
            except Exception:
                # The sessions of this batch are left out of the cache, so the next pass runs them again.
                logger.exception("Could not append %d sessions to the cache %s; stopping.", len(batch), cache)
                return RUNNER_FAILED
            try:
                _compact_if_needed(cache, args.compact_parts)
            except Exception:
                logger.exception("Could not compact the cache %s.", cache)
                return RUNNER_FAILED
        if not _refresh(lock, cache):
            return RUNNER_FAILED
        if stopped:
            break
    try:
        _compact_if_needed(cache, args.compact_parts)
    except Exception:
        logger.exception("Could not compact the cache %s.", cache)
        return RUNNER_FAILED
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
    if stopped == "runner-errors":
        return RUNNER_FAILED
    if runner_errors and not statuses.total() and not unsupported:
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
