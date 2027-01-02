"""End-to-end tests of ``qc-runner run`` on a local session table, mount and output folder, with a fake pipeline."""

import dataclasses
import datetime
import json
import logging
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from contraqctor.qc.results import RESULTS_FOLDER, read_manifest

from qc_runner import child, cli
from qc_runner.cli import main
from qc_runner.discover import processed_session_ids
from qc_runner.lock import LOCK_FILE, LockLost, RunLock, store_for
from qc_runner.process import Processed
from qc_runner.storage import _as_path, read_cache_manifest

TESTS = Path(__file__).parent
UTC = datetime.UTC


@pytest.fixture(autouse=True)
def fake_pipelines(monkeypatch):
    """Registers the fake pipelines through the env var hook, for the CLI and for the child processes."""
    path = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", str(TESTS) if not path else os.pathsep.join([str(TESTS), path]))
    monkeypatch.syspath_prepend(str(TESTS))
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results")


@pytest.fixture
def table(tmp_path):
    """A session table of three sessions in ``s3://aind-open-data/``."""
    schema = pa.schema(
        [
            pa.field("session_id", pa.large_string()),
            pa.field("date", pa.timestamp("us", tz="UTC")),
            pa.field("data_contract_version", pa.large_string()),
            pa.field("raw_s3_location", pa.string()),
        ]
    )
    rows = [
        {
            "session_id": f"s{day}",
            "date": datetime.datetime(2026, 1, day, tzinfo=UTC),
            "data_contract_version": "1.2.6",
            "raw_s3_location": f"s3://aind-open-data/a_{day}",
        }
        for day in (1, 2, 3)
    ]
    path = tmp_path / "session.parquet"
    pq.write_table(pa.Table.from_pylist(rows, schema=schema), path)
    return path


@pytest.fixture
def raw(tmp_path):
    folder = tmp_path / "raw"
    for day in (1, 2, 3):
        (folder / f"a_{day}").mkdir(parents=True)
    return folder


@pytest.fixture
def out(tmp_path):
    return tmp_path / "out"


@pytest.fixture
def run(table, raw, out):
    def run(*extra: str) -> int:
        return main(
            [
                "run",
                "--pipeline",
                "writes",
                "--session-table",
                str(table),
                "--output",
                str(out),
                "--mount",
                f"s3://aind-open-data/={raw}",
                *extra,
            ]
        )

    return run


def sessions(cache: Path) -> list[dict]:
    rows = []
    for part in read_manifest(cache)["tables"]["sessions"]:
        rows.extend(pq.read_table(cache / part).to_pylist())
    return rows


def test_run_processes_pending_sessions_in_batches(run, out):
    assert run("--batch-size", "2") == 0

    cache = out / "cache"
    assert len(read_manifest(cache)["tables"]["sessions"]) == 1
    assert processed_session_ids(cache) == {"s1", "s2", "s3"}
    rows = {row["session_id"]: row for row in sessions(cache)}
    assert rows["s1"]["asset_name"] == "a_1"
    assert rows["s1"]["location"] == "a_1"
    assert rows["s1"]["passed"] == 2 and rows["s1"]["failed"] == 1
    for day in (1, 2, 3):
        assert (out / f"a_{day}" / "results.json").exists()
        assert not (out / f"a_{day}" / RESULTS_FOLDER).exists()


def test_run_with_its_output_on_object_storage(run, tmp_path, monkeypatch):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    out = f"memory://qc-{uuid.uuid4().hex}"

    assert run("--output", out, "--batch-size", "2") == 0
    assert run("--output", out, "--retry", "s2") == 0

    assert processed_session_ids(f"{out}/cache") == {"s1", "s2", "s3"}
    assert len(read_cache_manifest(_as_path(f"{out}/cache"))["tables"]["sessions"]) == 1
    for day in (1, 2, 3):
        assert (_as_path(out) / f"a_{day}" / "results.json").exists()
    assert list(scratch.iterdir()) == [], "the local copies are deleted"


def test_second_run_processes_nothing(run, out):
    assert run("--batch-size", "2") == 0
    manifest = read_manifest(out / "cache")

    assert run("--batch-size", "2") == 0

    assert read_manifest(out / "cache")["tables"] == manifest["tables"]


def test_retry_reruns_a_session_and_compaction_keeps_one_run(run, out):
    assert run() == 0
    cache = out / "cache"
    first = {row["session_id"]: row["run_id"] for row in sessions(cache)}

    assert run("--retry", "s2") == 0

    assert len(read_manifest(cache)["tables"]["sessions"]) == 1
    rows = sessions(cache)
    assert sorted(row["session_id"] for row in rows) == ["s1", "s2", "s3"]
    latest = {row["session_id"]: row["run_id"] for row in rows}
    assert latest["s1"] == first["s1"]
    assert latest["s2"] != first["s2"]


def test_retry_only_leaves_other_pending_sessions_untouched(run, out):
    assert run("--back-off", "--retry-only", "--retry=s1", "--retry=s2") == 0
    assert processed_session_ids(out / "cache") == {"s1", "s2"}


def test_only_runs_the_named_sessions_that_are_pending(run, out):
    from qc_runner.runner_errors import SIDECAR, read_runner_errors

    assert run("--back-off", "--only=s1") == 0
    assert processed_session_ids(out / "cache") == {"s1"}
    before = sorted(path.name for path in (out / "cache").rglob("*.parquet"))
    flagged = {"attempts": 4, "last": datetime.datetime.now(UTC).isoformat(), "reason": "x", "flagged": True}
    (out / "cache" / SIDECAR).write_text(json.dumps({"s2": flagged}))

    # processed, held back and unknown: nothing runs, and the failures are still counted
    assert run("--back-off", "--only", "s1", "s2", "unknown") == 0
    assert processed_session_ids(out / "cache") == {"s1"}
    assert sorted(path.name for path in (out / "cache").rglob("*.parquet")) == before
    assert read_runner_errors(str(out / "cache"))["s2"].attempts == 4


def test_retry_only_fails_if_the_requested_session_is_unavailable(run, out):
    assert run("--retry-only", "--retry", "s1", "unknown") == 1
    assert processed_session_ids(out / "cache") == set()


def test_dry_run_lists_pending_and_writes_nothing(run, out, capsys):
    assert run("--dry-run") == 0

    assert not out.exists()
    printed = capsys.readouterr().out
    for session_id in ("s1", "s2", "s3"):
        assert session_id in printed
    assert "3" in printed


def test_limit_processes_the_newest(run, out):
    assert run("--limit", "1") == 0

    assert processed_session_ids(out / "cache") == {"s3"}


def test_logs_a_line_per_session_and_a_final_count(run, caplog):
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run() == 0

    lines = [record.getMessage() for record in caplog.records]
    for session_id in ("s1", "s2", "s3"):
        assert any(line.startswith(f"{session_id} failed") and "passed=2" in line for line in lines)
    assert any("3 sessions processed" in line for line in lines)


def test_unreadable_table_exits_nonzero_and_writes_nothing(out, raw, tmp_path, capsys):
    code = main(
        [
            "run",
            "--pipeline",
            "writes",
            "--session-table",
            str(tmp_path / "missing.parquet"),
            "--output",
            str(out),
            "--mount",
            f"s3://aind-open-data/={raw}",
        ]
    )

    assert code != 0
    assert "missing.parquet" in capsys.readouterr().err
    assert not out.exists()


def test_unknown_pipeline_exits_nonzero(table, out, raw, capsys):
    code = main(["run", "--pipeline", "nope", "--session-table", str(table), "--output", str(out)])

    assert code != 0
    assert "writes" in capsys.readouterr().err
    assert not out.exists()


def test_malformed_mount_is_rejected(run):
    with pytest.raises(SystemExit) as exc:
        main(["run", "--pipeline", "writes", "--session-table", "t", "--output", "o", "--mount", "no-equals"])

    assert exc.value.code != 0


def test_session_that_raises_is_skipped_and_the_pass_continues(run, out, monkeypatch, caplog):
    real = cli.process_session

    def flaky(row, **kwargs):
        if row.session_id == "s2":
            raise OSError("the output bucket is unreachable")
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", flaky)

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run("--batch-size", "2") == 0

    assert processed_session_ids(out / "cache") == {"s1", "s3"}
    assert "the output bucket is unreachable" in caplog.text
    assert any("1 runner error" in record.getMessage() for record in caplog.records)


def test_a_batch_where_every_session_raises_still_finishes_and_exits_zero(run, out, monkeypatch):
    real = cli.process_session
    attempted = []

    def broken_first_batch(row, **kwargs):
        attempted.append(row.session_id)
        if row.session_id in ("s3", "s2"):
            raise OSError("the output bucket is unreachable")
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", broken_first_batch)

    assert run("--batch-size", "2") == 0

    assert attempted == ["s3", "s2", "s1"]
    assert processed_session_ids(out / "cache") == {"s1"}


@pytest.mark.parametrize("batch_size", ["1", "2", "3"])
def test_one_raising_session_among_successful_ones_exits_zero_at_any_batch_size(run, out, monkeypatch, batch_size):
    real = cli.process_session

    def flaky(row, **kwargs):
        if row.session_id == "s2":
            raise OSError("the output bucket is unreachable")
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", flaky)

    assert run("--batch-size", batch_size) == 0

    assert processed_session_ids(out / "cache") == {"s1", "s3"}


def test_every_session_raising_exits_nonzero_without_writing_the_cache(run, out, monkeypatch):
    def broken(row, **kwargs):
        raise OSError("the output bucket is unreachable")

    monkeypatch.setattr(cli, "process_session", broken)

    assert run() != 0

    # No part or manifest; the probe and the lock are gone. Only the runner errors are recorded (for the back-off).
    assert [path.name for path in (out / "cache").iterdir()] == ["runner-errors.json"]


def test_nothing_pending_exits_zero(run, out):
    assert run() == 0

    assert run() == 0


def test_retry_of_an_id_not_in_the_table_is_warned(run, caplog):
    with caplog.at_level(logging.WARNING, logger="qc_runner"):
        assert run("--retry", "ghost") == 0

    assert any(record.levelno == logging.WARNING and "ghost" in record.getMessage() for record in caplog.records)


def test_retry_of_a_session_without_a_mount_is_warned(table, out, tmp_path, caplog):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    args = ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(out)]
    with caplog.at_level(logging.WARNING, logger="qc_runner"):
        assert main([*args, "--mount", f"s3://other-bucket/={elsewhere}", "--retry", "s2", "--dry-run"]) == 0

    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any("s2" in line and "mount" in line for line in warnings)


@pytest.mark.parametrize("abbreviated", ["--out", "--sess", "--pipe"])
def test_abbreviated_options_are_rejected(table, out, raw, abbreviated):
    full = {"--out": "--output", "--sess": "--session-table", "--pipe": "--pipeline"}[abbreviated]
    options = {"--pipeline": "writes", "--session-table": str(table), "--output": str(out)}
    argv = ["run", "--mount", f"s3://aind-open-data/={raw}", "--dry-run"]
    for option, value in options.items():
        argv += [abbreviated if option == full else option, value]

    with pytest.raises(SystemExit) as exc:
        main(argv)

    assert exc.value.code != 0


def test_a_pass_while_another_holds_the_lock_does_nothing(run, out, monkeypatch, caplog):
    held = RunLock(store_for(str(out / "cache")), datetime.timedelta(hours=6))
    assert held.acquire()
    called = []
    monkeypatch.setattr(cli, "process_session", lambda row, **kwargs: called.append(row))

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run() == 0

    assert called == []
    assert not (out / "cache" / "manifest.json").exists()
    assert json.loads((out / "cache" / LOCK_FILE).read_text())["token"] == held.token
    assert any("holds the run lock" in record.getMessage() for record in caplog.records)


def test_a_stale_lock_is_taken_over_and_released(run, out):
    (out / "cache").mkdir(parents=True)
    stale = datetime.datetime.now(UTC) - datetime.timedelta(hours=2)
    (out / "cache" / LOCK_FILE).write_text(json.dumps({"host": "h", "pid": 1, "heartbeat": stale.isoformat()}))

    assert run("--lock-stale-after", "1") == 0

    assert processed_session_ids(out / "cache") == {"s1", "s2", "s3"}
    assert not (out / "cache" / LOCK_FILE).exists()


def test_the_lock_is_released_after_an_exception(run, out, monkeypatch):
    def interrupted(row, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "process_session", interrupted)

    with pytest.raises(KeyboardInterrupt):
        run()

    assert not (out / "cache" / LOCK_FILE).exists()


def test_the_heartbeat_is_refreshed_after_each_batch(run, out, monkeypatch):
    refreshes = []
    real = RunLock.refresh

    def refresh(self):
        refreshes.append(json.loads((out / "cache" / LOCK_FILE).read_text())["heartbeat"])
        real(self)

    monkeypatch.setattr(RunLock, "refresh", refresh)

    assert run("--batch-size", "1") == 0

    assert len(refreshes) == 6  # after each of the three sessions and after each of the three batches


def test_max_runtime_starts_no_new_session_then_appends_and_exits(run, out, monkeypatch, caplog):
    now = [0.0]
    monkeypatch.setattr(cli, "_clock", lambda: now[0])
    real = cli.process_session

    def slow(row, **kwargs):
        now[0] += 3600.0  # each session takes an hour
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", slow)

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run("--max-runtime", "1.5", "--batch-size", "10") == 0

    assert processed_session_ids(out / "cache") == {"s3", "s2"}
    assert any("--max-runtime" in record.getMessage() for record in caplog.records)
    assert not (out / "cache" / LOCK_FILE).exists()


def test_an_output_that_cannot_be_written_exits_nonzero_before_any_session(run, out, monkeypatch, capsys):
    def broken(store):
        raise PermissionError("Access Denied")

    monkeypatch.setattr(cli, "probe", broken)
    called = []
    monkeypatch.setattr(cli, "process_session", lambda row, **kwargs: called.append(row))

    assert run() == 1

    assert called == []
    assert "Access Denied" in capsys.readouterr().err


def test_runner_errors_in_a_row_stop_the_pass_after_appending_what_succeeded(run, out, monkeypatch):
    monkeypatch.setattr(cli, "MAX_CONSECUTIVE_RUNNER_ERRORS", 2)
    real = cli.process_session
    attempted = []

    def failing_after_first(row, **kwargs):
        attempted.append(row.session_id)
        if row.session_id != "s3":
            raise OSError("ExpiredToken")
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", failing_after_first)

    assert run("--batch-size", "10") == 1

    assert attempted == ["s3", "s2", "s1"]
    assert processed_session_ids(out / "cache") == {"s3"}
    assert not (out / "cache" / LOCK_FILE).exists()


def test_a_success_resets_the_runner_error_count(run, out, monkeypatch):
    monkeypatch.setattr(cli, "MAX_CONSECUTIVE_RUNNER_ERRORS", 2)
    real = cli.process_session

    def flaky(row, **kwargs):
        if row.session_id != "s2":
            raise OSError("ExpiredToken")
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", flaky)

    assert run() == 0

    assert processed_session_ids(out / "cache") == {"s2"}


def test_the_cache_is_compacted_after_each_append(run, out, monkeypatch):
    compactions = []
    real = cli.compact_cache

    def counting(cache):
        compactions.append(len(read_manifest(cache)["tables"]["sessions"]))
        return real(cache)

    monkeypatch.setattr(cli, "compact_cache", counting)

    assert run("--batch-size", "1") == 0

    assert compactions == [1, 2, 2]  # after each of the three appends (the part count it found)
    assert len(read_manifest(out / "cache")["tables"]["sessions"]) == 1


def test_every_table_is_one_part_after_a_pass_of_several_batches(run, out):
    assert run("--batch-size", "1") == 0

    tables = read_manifest(out / "cache")["tables"]
    assert set(tables) == {"sessions", "results", "metrics"}
    assert {name: len(parts) for name, parts in tables.items()} == {"sessions": 1, "results": 1, "metrics": 1}
    assert processed_session_ids(out / "cache") == {"s1", "s2", "s3"}


def test_the_probe_and_the_lock_are_deleted_after_a_pass(run, out):
    assert run() == 0

    names = {path.name for path in (out / "cache").iterdir()}
    assert not any(name.startswith(".runner-probe") for name in names)
    assert LOCK_FILE not in names


def test_timed_out_and_failing_sessions_are_listed_for_retry(run, out, monkeypatch, caplog):
    real = cli.process_session

    def mixed(row, **kwargs):
        if row.session_id == "s1":
            raise OSError("unreachable")
        processed = real(row, **kwargs)
        return dataclasses.replace(processed, timed_out=row.session_id == "s3")

    monkeypatch.setattr(cli, "process_session", mixed)

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run() == 0

    assert any(record.getMessage() == "To run them again: --retry s3 s1" for record in caplog.records)


@pytest.mark.parametrize("option", ["--session-timeout", "--max-runtime", "--lock-stale-after"])
@pytest.mark.parametrize("value", ["0", "-1", "nan"])
def test_durations_must_be_positive(run, option, value):
    with pytest.raises(SystemExit) as exc:
        run(option, value)

    assert exc.value.code != 0


def test_the_heartbeat_is_refreshed_after_each_session(run, monkeypatch):
    refreshes = []
    real = RunLock.refresh
    real_process = cli.process_session

    def refresh(self):
        refreshes.append(len(processed))
        real(self)

    processed = []

    def recording(row, **kwargs):
        processed.append(row.session_id)
        if row.session_id == "s2":
            raise OSError("unreachable")
        return real_process(row, **kwargs)

    monkeypatch.setattr(RunLock, "refresh", refresh)
    monkeypatch.setattr(cli, "process_session", recording)

    assert run("--batch-size", "10") == 0

    assert refreshes == [1, 2, 3, 3]  # after each session (including the runner error), then after the batch


def test_a_lock_taken_over_mid_batch_stops_the_pass_without_appending(run, out, monkeypatch):
    def lost(self):
        raise LockLost("taken over")

    monkeypatch.setattr(RunLock, "refresh", lost)

    assert run("--batch-size", "10") == 1

    assert not (out / "cache" / "manifest.json").exists()


# Parallel workers and the memory cap.


def test_workers_run_concurrently(table, raw, out, tmp_path, monkeypatch):
    rows = pq.read_table(table).to_pylist()
    rows.append({**rows[-1], "session_id": "s4", "raw_s3_location": "s3://aind-open-data/a_4"})
    pq.write_table(pa.Table.from_pylist(rows, schema=pq.read_schema(table)), table)
    (raw / "a_4").mkdir()
    from contraqctor.qc.base import Result, Status
    from contraqctor.qc.results import read_results, write_results

    def sleepy(row, *, output_root, **kwargs):
        time.sleep(1.0)
        result = Result(status=Status.PASSED, result=None, test_name="t", suite_name="S")
        folder = write_results({"fake": [result]}, Path(output_root) / row.asset_name)
        return Processed(row=row, location=str(folder), results=read_results(folder), seconds=1.0, peak_rss_bytes=1)

    appends = []
    real_append = cli.append_to_cache

    def recording_append(cache, entries):
        appends.append((threading.current_thread() is threading.main_thread(), len(entries)))
        return real_append(cache, entries)

    monkeypatch.setattr(cli, "process_session", sleepy)
    monkeypatch.setattr(cli, "append_to_cache", recording_append)
    start = time.monotonic()

    assert main(
        ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(out),
         "--mount", f"s3://aind-open-data/={raw}", "--workers", "2", "--batch-size", "2"]
    ) == 0  # fmt: skip

    assert time.monotonic() - start < 3
    assert processed_session_ids(out / "cache") == {"s1", "s2", "s3", "s4"}
    assert appends == [(True, 2), (True, 2)]
    assert len(read_manifest(out / "cache")["tables"]["sessions"]) == 1


def test_one_worker_failure_does_not_stop_others(run, raw, out, monkeypatch, caplog):
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:allocates_if_marked")
    (raw / "a_2" / "allocate").write_text("")

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run("--workers", "2", "--worker-memory-gb", "0.75") == 0

    assert processed_session_ids(out / "cache") == {"s1", "s3"}
    lines = [record.getMessage() for record in caplog.records]
    assert any(line.startswith("s2 runner-error: stopped at 0.75 GB") for line in lines)
    assert "To run them again: --retry s2" in lines
    assert (out / "a_2" / "results.json").exists()  # the error results, which the next pass replaces


def test_session_log_line_has_measurements(run, caplog):
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run() == 0

    lines = [record.getMessage() for record in caplog.records if record.getMessage().startswith("s1 failed")]
    assert len(lines) == 1
    assert re.search(r" seconds=\d+(\.\d+)? peak_rss_mb=\d+$", lines[0])


@pytest.mark.parametrize("option", ["--workers", "--worker-memory-gb"])
def test_workers_and_memory_cap_must_be_positive(run, option):
    with pytest.raises(SystemExit) as exc:
        run(option, "0")

    assert exc.value.code != 0


def test_the_memory_cap_is_passed_to_each_session(run, monkeypatch):
    caps = []
    real = cli.process_session

    def recording(row, **kwargs):
        caps.append(kwargs["memory_cap_bytes"])
        return real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", recording)

    assert run("--limit", "1") == 0
    assert run("--limit", "1", "--worker-memory-gb", "2") == 0

    assert caps == [int(1.25 * 1024**3), 2 * 1024**3]


# Stopping a pass: the running sessions are killed before the lock is released.


def _descendants() -> set[int]:
    import psutil

    alive = set()
    for process in psutil.Process().children(recursive=True):
        try:
            if process.status() != psutil.STATUS_ZOMBIE:
                alive.add(process.pid)
        except psutil.NoSuchProcess:
            pass
    return alive


@pytest.fixture
def hanging(raw, monkeypatch):
    """s3 writes results at once; s2 and s1 hang (each a real QC subprocess)."""
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:hangs_unless_marked")
    (raw / "a_3" / "fast").write_text("")
    return _descendants()


def test_a_lock_lost_mid_pass_kills_the_running_sessions_and_writes_nothing(run, out, hanging, monkeypatch):
    def lost(self):
        raise LockLost("taken over")

    monkeypatch.setattr(RunLock, "refresh", lost)
    start = time.monotonic()

    assert run("--workers", "3", "--session-timeout", "120") == 1

    assert time.monotonic() - start < 30
    assert _descendants() - hanging == set()
    assert not (out / "cache" / "manifest.json").exists()
    assert not (out / "a_2").exists() and not (out / "a_1").exists()


def test_an_interrupt_kills_the_running_sessions_before_the_lock_is_released(run, out, hanging, monkeypatch):
    real_wait = cli.wait
    lock_seen = []

    def interrupted(futures, **kwargs):
        done, _ = real_wait(futures, **kwargs)
        if not done:  # s3 is in; s2 and s1 hang
            raise KeyboardInterrupt
        return done, set(futures) - done

    real_release = RunLock.release

    def release(self):
        lock_seen.append(_descendants() - hanging)
        real_release(self)

    monkeypatch.setattr(cli, "wait", interrupted)
    monkeypatch.setattr(RunLock, "release", release)
    start = time.monotonic()

    with pytest.raises(KeyboardInterrupt):
        run("--workers", "3", "--session-timeout", "120", "--batch-size", "10")

    assert time.monotonic() - start < 30
    assert lock_seen == [set()]  # no session process was left when the lock was released
    assert not (out / "cache" / LOCK_FILE).exists()
    assert not (out / "cache" / "manifest.json").exists()


def test_a_second_interrupt_while_stopping_still_waits_for_the_sessions(run, out, hanging, monkeypatch):
    real_wait = cli.wait
    interrupts = []
    lock_seen = []

    def interrupted(futures, **kwargs):
        if "timeout" in kwargs:  # the pass's loop: interrupt it once s3 is in and s2 and s1 hang
            done, _ = real_wait(futures, **kwargs)
            if not done:
                interrupts.append("main")
                raise KeyboardInterrupt
            return done, set(futures) - done
        if "shutdown" not in interrupts:  # the first wait for the stopping sessions: a second Ctrl-C
            interrupts.append("shutdown")
            raise KeyboardInterrupt
        return real_wait(futures, **kwargs)

    real_release = RunLock.release

    def release(self):
        lock_seen.append(_descendants() - hanging)
        real_release(self)

    monkeypatch.setattr(cli, "wait", interrupted)
    monkeypatch.setattr(RunLock, "release", release)

    with pytest.raises(KeyboardInterrupt):
        run("--workers", "3", "--session-timeout", "120", "--batch-size", "10")

    assert interrupts == ["main", "shutdown"]
    assert lock_seen == [set()]  # the sessions' processes had exited before the lock was released
    assert _descendants() - hanging == set()


def test_shutdown_does_not_wait_on_a_session_cancelled_before_it_started():
    from concurrent.futures import ThreadPoolExecutor

    gate = threading.Event()
    pool = ThreadPoolExecutor(max_workers=1)
    futures = [pool.submit(gate.wait, 30), pool.submit(time.sleep, 0)]  # the second is queued, never started
    threading.Timer(0.5, gate.set).start()
    stopper = threading.Thread(target=cli._shutdown, args=(pool, futures), daemon=True)

    stopper.start()
    stopper.join(10)

    assert not stopper.is_alive()
    assert futures[1].cancelled() and futures[0].done()


def test_sigterm_stops_the_pass_and_kills_the_running_sessions(run, out, hanging, caplog):
    import signal

    threading.Timer(4.0, signal.raise_signal, (signal.SIGTERM,)).start()
    start = time.monotonic()

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run("--workers", "2", "--session-timeout", "120", "--batch-size", "10") == 1

    assert time.monotonic() - start < 30
    assert _descendants() - hanging == set()
    assert not (out / "cache" / "manifest.json").exists()
    assert not (out / "cache" / LOCK_FILE).exists()
    assert "SIGTERM" in caplog.text
    assert not isinstance(signal.getsignal(signal.SIGTERM), cli._OnSigterm)  # restored


def _over_cap(row, *, output_root, **kwargs):
    from contraqctor.qc.base import Result, Status
    from contraqctor.qc.results import read_results, write_results

    result = Result(status=Status.ERROR, result=None, test_name="t", suite_name="S", message="stopped")
    folder = write_results({"runner": [result]}, Path(output_root) / row.asset_name)
    return Processed(
        row=row, location=str(folder), results=read_results(folder), stopped_for_memory=True, peak_rss_bytes=2**31
    )


def test_memory_stops_do_not_count_as_consecutive_runner_errors(run, out, monkeypatch, caplog):
    monkeypatch.setattr(cli, "MAX_CONSECUTIVE_RUNNER_ERRORS", 2)
    real = cli.process_session

    def big_first(row, **kwargs):
        return _over_cap(row, **kwargs) if row.session_id in ("s3", "s2") else real(row, **kwargs)

    monkeypatch.setattr(cli, "process_session", big_first)

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run() == 0

    assert processed_session_ids(out / "cache") == {"s1"}
    assert "To run them again: --retry s3 s2" in [record.getMessage() for record in caplog.records]


def test_a_pass_of_only_memory_stops_is_not_a_runner_failure(run, out, monkeypatch):
    monkeypatch.setattr(cli, "process_session", _over_cap)

    assert run() == 0

    assert not (out / "cache" / "manifest.json").exists()


def test_the_unsupported_line_has_measurements(run, monkeypatch, caplog):
    def unsupported(row, **kwargs):
        return Processed(
            row=row, location="x", results=None, unsupported_version="0.5.0", seconds=2.04, peak_rss_bytes=50 * 2**20
        )

    monkeypatch.setattr(cli, "process_session", unsupported)

    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run("--limit", "1") == 0

    assert "unsupported: s3 0.5.0 seconds=2.0 peak_rss_mb=50" in [record.getMessage() for record in caplog.records]


# Discovery from the metadata database (a fake client, synthetic records) and inferred unsupported versions.

DB_SESSIONS = ("900001_2026-01-05_10-00-00", "900002_2026-01-06_10-00-00")


class FakeDbClient:
    def __init__(self, records, error=None):
        self.records = records
        self.error = error
        self.calls: list[dict] = []

    def retrieve_docdb_records(self, filter_query=None, projection=None, paginate_batch_size=None, **kwargs):
        self.calls.append({"filter_query": filter_query, **kwargs})
        if self.error is not None:
            raise self.error
        return list(self.records)


def _db_record(name: str, version: str | None) -> dict:
    code = [{"name": "aind-behavior-vr-foraging", "version": version}] if version else []
    return {
        "name": name,
        "location": f"s3://aind-open-data/{name}",
        "acquisition": {"acquisition_start_time": f"{name[7:17]}T10:00:00Z", "data_streams": [{"code": code}]},
    }


@pytest.fixture
def db(tmp_path, monkeypatch):
    """A platform found in the metadata DB: one session with a version, one whose inferred version is unsupported."""
    from aind_data_access_api import document_db

    records = [_db_record(DB_SESSIONS[0], "1.3.6"), _db_record(DB_SESSIONS[1], None)]
    client = FakeDbClient(records)
    monkeypatch.setattr(document_db, "MetadataDbClient", lambda **kwargs: client)
    raw = tmp_path / "dbraw"
    for name in DB_SESSIONS:
        (raw / name).mkdir(parents=True)
    config = tmp_path / "platforms.yaml"
    config.write_text(
        "platforms:\n"
        "  - id: db\n    pipeline: writes\n    output: o\n"
        "    query: qc_runner.discover:query_metadata_db\n"
        '    query_filter: \'{"acquisition.acquisition_type": "AindVrForaging"}\'\n'
        "    version_code_name: aind-behavior-vr-foraging\n"
        "    version_inference: fake_pipelines:infers_0_5_0\n"
        "    supported_versions:\n"
        "      - {versions: '>=0.6', supported: true}\n"
        "      - {versions: '<0.6', supported: false}\n",
        encoding="utf-8",
    )
    output = tmp_path / "dbout"

    def run_db(*extra: str) -> int:
        args = ["run", "--pipeline", "writes", "--platforms", str(config), "--output", str(output)]
        return main([*args, "--mount", f"s3://aind-open-data/={raw}", *extra])

    return client, output, run_db


def test_cli_records_unsupported_and_skips_next_pass(db, monkeypatch, caplog):
    from qc_runner.unsupported import read_unsupported

    _, output, run_db = db
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert run_db() == 0
    cache = output / "cache"
    assert read_unsupported(str(cache)) == {DB_SESSIONS[1]: "0.5.0"}
    assert processed_session_ids(cache) == {DB_SESSIONS[0]}
    assert not (output / DB_SESSIONS[1]).exists()
    messages = [record.getMessage() for record in caplog.records]
    assert any(message.startswith(f"unsupported: {DB_SESSIONS[1]} 0.5.0 seconds=") for message in messages)
    assert not any("runner-error" in message for message in messages)
    assert any("0 runner errors" in message for message in messages)

    started = []
    monkeypatch.setattr(cli, "process_session", lambda row, **kwargs: started.append(row.session_id))
    assert run_db() == 0
    assert started == []


def test_query_failure_raises(db, capsys):
    client, output, run_db = db
    client.error = ConnectionError("the metadata DB is unreachable")
    assert run_db() == 1
    err = capsys.readouterr().err
    assert "Could not query the metadata database" in err and "ConnectionError" in err
    assert "the metadata DB is unreachable" not in err  # the exception type only, never its text
    assert not output.exists()


def test_a_lock_lost_after_an_unsupported_session_writes_no_sidecar(db, monkeypatch):
    from qc_runner.unsupported import SIDECAR

    _, output, run_db = db

    def lost(self):
        raise LockLost("taken over")

    monkeypatch.setattr(RunLock, "refresh", lost)
    assert run_db("--limit", "1", "--retry", DB_SESSIONS[1]) == 1
    assert not (output / "cache" / SIDECAR).exists()


# Runner errors: retried with --back-off 15, 30 and 60 minutes after each failure, then flagged.


def _raises_for(ids, started=None):
    real = cli.process_session

    def flaky(row, **kwargs):
        if started is not None:
            started.append(row.session_id)
        if row.session_id in ids:
            raise OSError("the session cannot be read")
        return real(row, **kwargs)

    return flaky


def _move_back(cache: Path, minutes: float) -> None:
    """Moves every recorded runner error's last failure ``minutes`` back from now."""
    from qc_runner.runner_errors import SIDECAR

    data = json.loads((cache / SIDECAR).read_text())
    for entry in data.values():
        entry["last"] = (datetime.datetime.now(UTC) - datetime.timedelta(minutes=minutes)).isoformat()
    (cache / SIDECAR).write_text(json.dumps(data))


def test_back_off_is_15_30_60_minutes_then_the_session_is_flagged(run, out, monkeypatch):
    from qc_runner.runner_errors import read_runner_errors

    cache = out / "cache"
    started = []
    monkeypatch.setattr(cli, "process_session", _raises_for({"s2"}, started))
    run("--back-off")
    entry = read_runner_errors(str(cache))["s2"]
    assert (entry.attempts, entry.flagged, entry.reason) == (1, False, "could not process the session")
    assert datetime.datetime.now(UTC) - entry.last < datetime.timedelta(minutes=5)
    assert processed_session_ids(cache) == {"s1", "s3"}  # the others are not held up

    for attempts, wait in ((1, 15), (2, 30), (3, 60)):
        started.clear()
        _move_back(cache, wait - 1)
        run("--back-off")
        assert started == [], (attempts, wait)  # still in its back-off
        _move_back(cache, wait + 1)
        run("--back-off")
        assert started == ["s2"], (attempts, wait)  # retried, and fails again
        entry = read_runner_errors(str(cache))["s2"]
        assert entry.attempts == attempts + 1
    # The 3rd automatic retry failed (4 failures in all): flagged, never retried automatically.
    assert entry.flagged is True
    started.clear()
    _move_back(cache, 60 * 24 * 30)
    run("--back-off")
    assert started == []


def test_a_flagged_session_is_reset_by_a_manual_retry_only(run, out, monkeypatch):
    from qc_runner.runner_errors import SIDECAR, read_runner_errors

    cache = out / "cache"
    started = []
    real = cli.process_session
    monkeypatch.setattr(cli, "process_session", _raises_for({"s2"}, started))
    run("--back-off")  # s1 and s3 are processed; s2 fails
    flagged = {"attempts": 4, "last": datetime.datetime.now(UTC).isoformat(), "reason": "x", "flagged": True}
    (cache / SIDECAR).write_text(json.dumps({"s2": flagged}))
    started.clear()

    run("--back-off")
    assert started == [] and read_runner_errors(str(cache))["s2"].flagged is True

    run("--retry", "s2")
    assert started == ["s2"]
    entry = read_runner_errors(str(cache))["s2"]
    assert (entry.attempts, entry.flagged) == (1, False)

    (cache / SIDECAR).write_text(json.dumps({"s2": flagged}))
    started.clear()
    run("--back-off", "--retry", "s2")  # named by --retry: run and reset too
    assert started == ["s2"] and read_runner_errors(str(cache))["s2"].attempts == 1

    # Once processed, it is forgotten.
    monkeypatch.setattr(cli, "process_session", real)
    _move_back(cache, 16)
    assert run("--back-off") == 0
    assert read_runner_errors(str(cache)) == {}
    assert processed_session_ids(cache) == {"s1", "s2", "s3"}


def test_memory_stops_are_recorded_as_runner_errors(run, out, monkeypatch):
    from qc_runner.runner_errors import read_runner_errors

    monkeypatch.setattr(cli, "process_session", lambda row, **kwargs: _over_cap(row, **kwargs))
    assert run("--limit", "1", "--worker-memory-gb", "1.5") == 0
    entry = read_runner_errors(str(out / "cache"))["s3"]
    assert entry.reason == "stopped at 1.5 GB" and entry.attempts == 1 and not entry.flagged


def test_without_back_off_nothing_is_held_back(run, out, monkeypatch):
    started = []
    monkeypatch.setattr(cli, "process_session", _raises_for({"s2"}, started))
    run("--back-off")
    started.clear()
    run()  # a run by hand without --back-off
    assert started == ["s2"]


def test_query_option_and_variable_replace_the_registry_filter(db, monkeypatch, capsys):
    client, _, run_db = db
    assert run_db("--dry-run") == 0
    assert client.calls[-1]["filter_query"] == {"acquisition.acquisition_type": "AindVrForaging"}
    monkeypatch.setenv("QC_RUNNER_QUERY", '{"from": "env"}')
    assert run_db("--dry-run") == 0
    assert client.calls[-1]["filter_query"] == {"from": "env"}
    assert run_db("--dry-run", "--query", '{"from": "option", "n": {"$gte": "1.0.0"}}') == 0
    assert client.calls[-1]["filter_query"] == {"from": "option", "n": {"$gte": "1.0.0"}}
    with pytest.raises(SystemExit):
        run_db("--dry-run", "--query", '{"VerySpecificValue": oops}')
    err = capsys.readouterr().err
    assert "--query" in err and "not valid JSON" in err and "VerySpecificValue" not in err
    monkeypatch.setenv("QC_RUNNER_QUERY", '["VerySpecificValue"]')
    assert run_db("--dry-run") == 1
    err = capsys.readouterr().err
    assert "QC_RUNNER_QUERY" in err and "VerySpecificValue" not in err


def test_five_broken_newest_sessions_do_not_block_the_older_ones(run, table, raw, out, monkeypatch):
    from qc_runner.runner_errors import read_runner_errors

    rows = [
        {
            "session_id": f"s{day}",
            "date": datetime.datetime(2026, 1, day, tzinfo=UTC),
            "data_contract_version": "1.2.6",
            "raw_s3_location": f"s3://aind-open-data/a_{day}",
        }
        for day in range(1, 8)
    ]
    pq.write_table(pa.Table.from_pylist(rows, schema=pq.read_schema(table)), table)
    for day in range(1, 8):
        (raw / f"a_{day}").mkdir(parents=True, exist_ok=True)
    broken = {"s3", "s4", "s5", "s6", "s7"}  # the five newest
    monkeypatch.setattr(cli, "MAX_CONSECUTIVE_RUNNER_ERRORS", 5)
    monkeypatch.setattr(cli, "process_session", _raises_for(broken))
    assert run("--back-off", "--workers", "1") == 1  # nothing processed: the pass stops after 5 in a row
    assert set(read_runner_errors(str(out / "cache"))) == broken

    started = []
    monkeypatch.setattr(cli, "process_session", _raises_for(broken, started))
    assert run("--back-off", "--workers", "1") == 0
    assert started == ["s2", "s1"]  # the next pass moves past them to the older sessions
    assert processed_session_ids(out / "cache") == {"s1", "s2"}


# Final fix wave: retry tables of a platform without a version column, a bare run in the service's container, and the
# raw data mount's health.


def _versioned_table(path: Path, rows: list[tuple[str, str | None]], column: str | None = "version") -> Path:
    """A session table of ``(session_id, version)`` rows (``sN`` at ``a_N``), with the versions in ``column``."""
    records = []
    for session_id, version in rows:
        record = {
            "session_id": session_id,
            "raw_s3_location": f"s3://aind-open-data/a_{session_id[1:]}",
            "data_contract_version": "1",
            "date": datetime.datetime(2026, 1, int(session_id[1:]), tzinfo=UTC),
        }
        if column is not None:
            record[column] = version
        records.append(record)
    pq.write_table(pa.Table.from_pylist(records), path)
    return path


def _registry(path: Path, body: str) -> Path:
    path.write_text(
        "platforms:\n  - id: p\n    pipeline: writes\n" + body + "    supported_versions:\n"
        "      - {versions: '>=1.0', supported: true}\n"
        "      - {versions: '<1.0', supported: false}\n",
        encoding="utf-8",
    )
    return path


def test_a_retry_table_for_a_platform_without_a_version_column_runs_its_sessions(tmp_path, raw, out):
    # Found in the metadata database: no version_column, no version_inference (as AindVrForaging).
    config = _registry(tmp_path / "registry.yaml", "    output: o\n    query: qc_runner.discover:query_metadata_db\n")
    table = _versioned_table(tmp_path / "retry.parquet", [("s1", "1.3.0"), ("s2", "1.0.0"), ("s3", "0.5.0")])
    base = ["run", "--platforms", str(config), "--platform", "p", "--output", str(out)]
    mount = ["--mount", f"s3://aind-open-data/={raw}"]
    assert main([*base, *mount, "--session-table", str(table), "--retry", "s1", "s2"]) == 0
    assert processed_session_ids(out / "cache") == {"s1", "s2"}  # s3's version is unsupported

    # A table with no version column at all is read too (its sessions have no version, so none is supported here).
    bare = _versioned_table(tmp_path / "bare.parquet", [("s3", None)], column=None)
    assert main([*base, *mount, "--session-table", str(bare), "--dry-run"]) == 0


def test_a_bare_run_takes_the_pipeline_output_and_mount_from_the_registry_and_the_environment(
    tmp_path, raw, monkeypatch, capsys
):
    table = _versioned_table(tmp_path / "s.parquet", [("s1", "1.1.0"), ("s2", "1.2.0")], column="dataset_version")
    registry_out, env_out = tmp_path / "registry-out", tmp_path / "env-out"
    config = _registry(
        tmp_path / "registry.yaml",
        f"    output: {registry_out.as_posix()}\n    session_table: {table.as_posix()}\n"
        f"    version_column: dataset_version\n    mount: s3://aind-open-data/={raw.as_posix()}\n",
    )
    monkeypatch.setenv("QC_RUNNER_PLATFORMS_FILE", str(config))
    monkeypatch.setenv("QC_RUNNER_OUTPUT", str(env_out))

    assert main(["run", "--platform", "p", "--dry-run"]) == 0  # the command the container test ran
    assert "2 sessions pending; listing 2." in capsys.readouterr().out
    assert main(["run"]) == 0
    assert processed_session_ids(env_out / "cache") == {"s1", "s2"}
    assert not registry_out.exists()  # never the registry's output when QC_RUNNER_OUTPUT says otherwise


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_an_unreadable_raw_mount_fails_the_pass_before_any_session(table, out, tmp_path, monkeypatch, caplog, state):
    mount = tmp_path / "mnt"
    if state == "empty":
        mount.mkdir()
    started = []
    monkeypatch.setattr(cli, "process_session", lambda row, **kwargs: started.append(row.session_id))
    args = ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(out)]
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert main([*args, "--mount", f"s3://aind-open-data/={mount}"]) == 1
    assert started == []
    assert "Raw data mount unavailable" in caplog.text and "No session is processed" in caplog.text
    assert not (out / "cache" / LOCK_FILE).exists()  # the lock is released
    assert not list((out / "cache").glob("*.parquet"))  # nothing cached


def test_sessions_failing_with_an_unreadable_mount_are_not_cached_and_stop_the_pass(
    table, raw, out, monkeypatch, caplog
):
    from qc_runner.runner_errors import read_runner_errors

    rows = [(f"s{day}", None) for day in range(1, 8)]
    _versioned_table(table, rows, column=None)
    for day in range(1, 8):
        (raw / f"a_{day}").mkdir(parents=True, exist_ok=True)
    dead = []
    real_problem = cli._folder_problem
    monkeypatch.setattr(
        cli,
        "_folder_problem",
        lambda folder: "OSError: Transport endpoint is not connected" if dead else real_problem(folder),
    )
    started = []

    def mount_dies(row, **kwargs):
        started.append(row.session_id)
        dead.append(True)
        raise OSError("Input/output error")

    monkeypatch.setattr(cli, "process_session", mount_dies)
    args = ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(out), "--workers", "1"]
    with caplog.at_level(logging.INFO, logger="qc_runner"):
        assert main([*args, "--mount", f"s3://aind-open-data/={raw}", "--back-off"]) == 1
    assert len(started) == cli.MAX_CONSECUTIVE_MOUNT_ERRORS  # the pass stopped
    assert "raw data unreadable" in caplog.text and "Raw data mount unavailable" in caplog.text
    assert read_runner_errors(str(out / "cache")) == {}  # not held back or flagged: the next pass runs them
    assert not list((out / "cache").glob("*.parquet"))  # not cached as QC errors


def test_a_qc_error_with_a_readable_mount_is_still_cached(run, out, monkeypatch):
    real = cli.process_session

    def errors(row, **kwargs):
        return real(row, **{**kwargs, "pipeline": "raises"})

    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results,raises=fake_pipelines:raises")
    monkeypatch.setattr(cli, "process_session", errors)
    assert run("--limit", "1") == 0
    assert processed_session_ids(out / "cache") == {"s3"}
