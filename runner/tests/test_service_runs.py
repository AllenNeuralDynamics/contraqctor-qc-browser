"""Starting runs: the subprocess command lines, the run lock, the log parsing, and the scheduler's passes every
interval."""

import datetime
import json
import sys
import threading

import pyarrow.parquet as pq
import pytest
from service_fakes import FakePopen, cli_output, day, platform, row, snapshot

from qc_runner.lock import LocalStore, RunLock
from qc_runner.service.runs import (
    LAST_CHECKED,
    SKIPPED_NOTE,
    Busy,
    LogParser,
    NothingToRetry,
    Paused,
    RunManager,
    Scheduler,
    lock_holder,
)
from qc_runner.service.stats import Snapshots
from qc_runner.service.store import FAILED, FINISHED, MANUAL, RETRY, SCHEDULED, SKIPPED, Store

EMPTY_PASS = cli_output(
    "0 sessions pending (10 in the table, 10 already processed); processing 0.",
    "0 sessions processed (none); 0 runner errors.",
)
"""A pass that found nothing to do."""
MINUTES = datetime.timedelta(minutes=1)

RUN_OUTPUT = [
    "2026-01-02 02:00:00,000 INFO qc_runner.cli: Platform AindVrForaging (VR Foraging).\n",
    *cli_output(
        "4 sessions pending (10 in the table, 6 already processed); processing 4.",
        "s1 passed passed=3 failed=0 warning=0 skipped=0 error=0",
        "s2 failed passed=2 failed=1 warning=0 skipped=0 error=0",
        "s3 error passed=0 failed=0 warning=0 skipped=0 error=1",
    ),
    "2026-01-02 02:00:05,000 ERROR qc_runner.cli: s4 runner-error: could not process the session; left out.\n",
    "Traceback (most recent call last):\n",
    "OSError: boom\n",
    *cli_output("3 sessions processed (1 error, 1 failed, 1 passed); 1 runner errors."),
    "2026-01-02 02:00:06,000 WARNING qc_runner.cli: Sessions that timed out (cached as errors): s3.\n",
    "2026-01-02 02:00:06,000 WARNING qc_runner.cli: Sessions with runner errors (not cached): s4.\n",
    "2026-01-02 02:00:06,000 WARNING qc_runner.cli: To run them again: --retry s3 s4\n",
]


def test_log_parser_follows_a_pass():
    parser = LogParser()
    for line in RUN_OUTPUT:
        parser.feed(line)
    assert (parser.pending, parser.planned, parser.done) == (4, 4, 4)
    assert parser.processed == 3
    assert parser.problems == 2
    assert parser.runner_errors == ["s4"]
    assert parser.failing == ["s3", "s4"]
    assert not parser.lock_held
    assert parser.last_error == "OSError: boom"


def test_log_parser_counts_unsupported_sessions_apart_from_problems():
    parser = LogParser()
    lines = cli_output(
        "2 sessions pending (2 in the table, 0 already processed); processing 2.",
        "s1 passed passed=3 failed=0 warning=0 skipped=0 error=0",
        "unsupported: s2 0.5.0",
        "1 sessions processed (1 passed); 0 runner errors.",
    )
    for line in lines:
        parser.feed(line)
    assert parser.unsupported == {"s2": "0.5.0"}
    assert parser.done == 2 and parser.processed == 1
    assert parser.problems == 0 and parser.runner_errors == [] and parser.failing == []


def test_log_parser_reads_a_dry_run_and_a_held_lock():
    parser = LogParser()
    for line in ["12 sessions pending; listing 2.\n", "a\t2026-01-01\ta\t/raw/a\n", "b\t-\tb\t/raw/b\n"]:
        parser.feed(line)
    assert (parser.pending, parser.planned, parser.done) == (12, 2, 2)
    held = LogParser()
    held.feed(cli_output("Another pass holds the run lock (host h, pid 1, started x, heartbeat y); exiting.")[0])
    assert held.lock_held


class Harness:
    def __init__(self, tmp_path, *, popen=None, lock_check=None, dry_run=False, rows=()):
        self.platform = platform(tmp_path)
        self.platforms = {self.platform.id: self.platform}
        self.store = Store(tmp_path / "data" / "state.sqlite")
        self.snapshots = Snapshots(self.platforms, loader=lambda p: snapshot(rows))
        self.popen = popen or FakePopen(RUN_OUTPUT)
        self.manager = RunManager(
            self.store,
            self.platforms,
            self.snapshots,
            data_dir=tmp_path / "data",
            platforms_path=tmp_path / "platforms.yaml",
            dry_run=dry_run,
            max_runtime_hours=20,
            python="python",
            popen=self.popen,
            lock_check=lock_check or (lambda p: None),
        )

    def start(self, trigger):
        run = self.manager.start(self.platform.id, trigger)
        self.manager.wait(run.id, 10)
        return self.store.run(run.id)


def test_run_now_starts_qc_runner_run_with_the_platform_args(tmp_path):
    harness = Harness(tmp_path)
    harness.store.queue("AindVrForaging", ["q2", "q1"])
    run = harness.start(MANUAL)
    command, kwargs = harness.popen.calls[0]
    assert command == [
        "python", "-m", "qc_runner.cli", "run", "--pipeline", "vr_foraging",
        "--session-table", str(tmp_path / "session.parquet"), "--output", str(tmp_path / "out"),
        "--mount", f"s3://aind-open-data/={tmp_path / 'raw'}",
        "--platforms", str(tmp_path / "platforms.yaml"), "--platform", "AindVrForaging", "--workers", "1",
        "--max-runtime", "20", "--back-off",
        "--retry-file", str(tmp_path / "data" / "retry" / "run-1.ids"),
    ]  # fmt: skip
    assert (tmp_path / "data" / "retry" / "run-1.ids").read_text() == "q1\nq2\n"
    assert kwargs["stderr"] is not None and kwargs["text"] is True
    assert run.status == FINISHED and run.trigger == MANUAL
    assert (run.sessions_processed, run.problems, run.runner_errors) == (3, 2, 1)
    assert run.failing_ids == ["s3", "s4"]
    assert run.retry_ids == ["q1", "q2"]
    assert run.exit_code == 0 and run.pid == 4242
    assert "To run them again" in run.log_tail
    log = (tmp_path / "data" / "logs" / f"run-{run.id}.log").read_text(encoding="utf-8")
    assert log.startswith("python -m") and "(2 sessions to re-run, listed in the --retry-file)" in log
    assert "q1" not in log.splitlines()[0]
    assert run.failure_reasons == {"s3": "timed out", "s4": "runner error: could not process the session; left out."}


def test_retry_runs_only_the_failing_sessions(tmp_path):
    rows = [row("s3", "1.3.2", day(3)), row("s4", "1.2.0", day(4)), row("other", "1.3.2", day(5))]
    harness = Harness(tmp_path, rows=rows)
    with pytest.raises(NothingToRetry):
        harness.manager.start("AindVrForaging", RETRY)
    harness.start(MANUAL)  # leaves s3 and s4 failing
    assert harness.manager.retry_ids("AindVrForaging") == ["s3", "s4"]
    harness.popen.lines = []
    run = harness.start(RETRY)
    command = harness.popen.calls[-1][0]
    table = command[command.index("--session-table") + 1]
    assert table == str(tmp_path / "data" / "retry" / f"run-{run.id}.parquet")
    ids = command[command.index("--retry-file") + 1]
    assert open(ids).read().split() == ["s3", "s4"]
    written = pq.read_table(table).to_pylist()
    assert sorted(item["session_id"] for item in written) == ["s3", "s4"]
    # The platform finds its sessions in the metadata DB (no version column): the table carries the metadata versions
    # in its "version" column, which qc-runner run reads (else every session would be left out as unsupported).
    assert {item["session_id"]: item["version"] for item in written} == {"s3": "1.3.2", "s4": "1.2.0"}
    assert run.trigger == RETRY and run.failing_ids == []
    assert harness.manager.retry_ids("AindVrForaging") == []


def test_dry_run_mode_adds_dry_run(tmp_path):
    harness = Harness(tmp_path, dry_run=True, popen=FakePopen(["3 sessions pending; listing 3.\n"]))
    run = harness.start(MANUAL)
    assert harness.popen.calls[0][0][-1] == "--dry-run"
    assert run.dry_run and run.pending == 3


def test_a_manual_run_while_one_goes_is_refused_and_a_scheduled_one_records_nothing(tmp_path):
    gate = threading.Event()
    harness = Harness(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    first = harness.manager.start("AindVrForaging", MANUAL)
    assert harness.manager.active("AindVrForaging").id == first.id
    with pytest.raises(Busy):
        harness.manager.start("AindVrForaging", MANUAL)
    assert harness.manager.start("AindVrForaging", SCHEDULED) is None
    assert [run.id for run in harness.store.runs("AindVrForaging")] == [first.id]
    gate.set()
    harness.manager.wait(first.id, 10)
    assert harness.manager.active("AindVrForaging") is None
    assert len(harness.popen.calls) == 1


def _hold_lock(tmp_path, heartbeat_age=datetime.timedelta(0)):
    lock = RunLock(LocalStore(tmp_path / "out" / "cache"), datetime.timedelta(hours=6))
    assert lock.acquire()
    if heartbeat_age:
        path = tmp_path / "out" / "cache" / "runner.lock"
        content = json.loads(path.read_text())
        content["heartbeat"] = (datetime.datetime.now(datetime.UTC) - heartbeat_age).isoformat()
        path.write_text(json.dumps(content))
    return lock


def test_lock_holder_reads_the_s3_lock_file(tmp_path):
    vrf = platform(tmp_path)
    assert lock_holder(vrf) is None
    _hold_lock(tmp_path)
    assert lock_holder(vrf)["token"]
    stale = platform(tmp_path / "stale")
    _hold_lock(tmp_path / "stale", datetime.timedelta(hours=7))
    assert lock_holder(stale) is None


def _scheduler(harness, now, every=15 * MINUTES):
    return Scheduler(harness.manager, harness.platforms, every=every, tz=datetime.UTC, clock=lambda: now[0])


def test_interval_starts_pass_when_idle(tmp_path):
    harness = Harness(tmp_path)
    now = [datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.UTC)]
    scheduler = _scheduler(harness, now)
    assert scheduler.due("AindVrForaging") == now[0]  # never ran: due at once
    [first] = scheduler.tick()
    harness.manager.wait(first.id, 10)
    assert harness.store.run(first.id).trigger == SCHEDULED
    assert "--back-off" in harness.popen.calls[0][0]
    assert scheduler.due("AindVrForaging") == now[0] + 15 * MINUTES
    now[0] += 14 * MINUTES
    assert scheduler.tick() == []
    now[0] += 1 * MINUTES
    [second] = scheduler.tick()  # counted from the start of the last pass
    harness.manager.wait(second.id, 10)
    assert len(harness.popen.calls) == 2
    # After a restart the next pass is still an interval after the last start.
    restarted = _scheduler(Harness(tmp_path), now)
    assert restarted.due("AindVrForaging") == now[0] + 15 * MINUTES
    assert _scheduler(harness, now, every=None).due("AindVrForaging") is None
    assert _scheduler(harness, now, every=None).tick() == []


def test_interval_no_overlap_and_no_skip_rows(tmp_path):
    gate = threading.Event()
    harness = Harness(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    now = [datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.UTC)]
    scheduler = _scheduler(harness, now)
    [going] = scheduler.tick()
    for _ in range(8):  # two hours of backlog: every tick does nothing and records nothing
        now[0] += 15 * MINUTES
        assert scheduler.tick() == []
    assert [run.id for run in harness.store.runs("AindVrForaging")] == [going.id]
    gate.set()
    harness.manager.wait(going.id, 10)
    [next_pass] = scheduler.tick()
    harness.manager.wait(next_pass.id, 10)
    assert len(harness.popen.calls) == 2
    # Another process holding the S3 run lock: silent too, and tried again only an interval later.
    checks = []
    held = Harness(tmp_path / "held", lock_check=lambda p: checks.append(p) or {"token": "other"})
    held_scheduler = _scheduler(held, now)
    assert held_scheduler.tick() == [] and held.store.runs("AindVrForaging") == [] and held.popen.calls == []
    now[0] += 1 * MINUTES
    assert held_scheduler.tick() == [] and len(checks) == 1
    now[0] += 14 * MINUTES
    assert held_scheduler.tick() == [] and len(checks) == 2 and held.store.runs("AindVrForaging") == []


def test_paused_no_pass(tmp_path):
    harness = Harness(tmp_path)
    now = [datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.UTC)]
    scheduler = _scheduler(harness, now)
    harness.store.set_paused("AindVrForaging", True)
    for _ in range(3):
        assert scheduler.tick() == []
        now[0] += 15 * MINUTES
    assert harness.popen.calls == [] and harness.store.runs("AindVrForaging") == []
    with pytest.raises(Paused):
        harness.manager.start("AindVrForaging", SCHEDULED)
    harness.store.set_paused("AindVrForaging", False)
    [run] = scheduler.tick()
    harness.manager.wait(run.id, 10)
    assert len(harness.popen.calls) == 1


def test_a_pause_that_lands_while_starting_is_seen_under_the_lock(tmp_path):
    harness = Harness(tmp_path)
    store = harness.store
    real = store.paused
    calls = []

    def paused(platform_id):
        calls.append(platform_id)
        # Not paused at the first check; paused by the time the start takes the manager's lock.
        return None if len(calls) == 1 else datetime.datetime.now(datetime.UTC)

    store.paused = paused
    with pytest.raises(Paused):
        harness.manager.start("AindVrForaging", MANUAL)
    store.paused = real
    assert len(calls) == 2 and not harness.manager.busy("AindVrForaging") and harness.popen.calls == []


def test_empty_pass_not_in_history(tmp_path):
    harness = Harness(tmp_path, popen=FakePopen(EMPTY_PASS))
    now = [datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.UTC)]
    scheduler = _scheduler(harness, now)
    [run] = scheduler.tick()
    harness.manager.wait(run.id, 10)
    assert harness.store.runs("AindVrForaging") == [] and harness.store.run(run.id) is None
    assert not (tmp_path / "data" / "logs" / f"run-{run.id}.log").exists()
    assert harness.store.setting("AindVrForaging", LAST_CHECKED) is not None  # the status page's "last checked"
    assert not harness.manager.busy("AindVrForaging")
    # A pass with work is kept, and so is a manual run that found nothing.
    harness.popen.lines = RUN_OUTPUT
    now[0] += 15 * MINUTES
    [kept] = scheduler.tick()
    harness.manager.wait(kept.id, 10)
    assert [item.id for item in harness.store.runs("AindVrForaging")] == [kept.id]
    harness.popen.lines = EMPTY_PASS
    manual = harness.start(MANUAL)
    assert manual.status == FINISHED and harness.store.run(manual.id) is not None
    # A scheduled pass whose subprocess found the lock held is dropped too.
    harness.popen.lines = cli_output(
        "Another pass holds the run lock (host h, pid 1, started x, heartbeat y); exiting."
    )
    now[0] = datetime.datetime.now(datetime.UTC) + 15 * MINUTES  # the manual run's start counts as the last one
    [held] = scheduler.tick()
    harness.manager.wait(held.id, 10)
    assert harness.store.run(held.id) is None


def test_manual_retry_ignores_backoff(tmp_path):
    rows = [row("s3", "1.3.2", day(3)), row("s4", "1.2.0", day(4))]
    harness = Harness(tmp_path, rows=rows)
    harness.start(MANUAL)  # leaves s3 and s4 failing
    harness.popen.lines = []
    harness.start(RETRY)
    command = harness.popen.calls[-1][0]
    assert "--back-off" not in command
    assert "--back-off" in harness.popen.calls[0][0]


def test_a_manual_run_with_the_lock_held_is_recorded_as_skipped(tmp_path):
    harness = Harness(tmp_path, lock_check=lock_holder)
    _hold_lock(tmp_path)
    run = harness.manager.start("AindVrForaging", MANUAL)
    assert run.status == SKIPPED and run.note == SKIPPED_NOTE
    assert harness.popen.calls == []


def test_a_lock_that_cannot_be_read_is_a_failed_run(tmp_path):
    def broken(platform):
        raise PermissionError("AccessDenied")

    harness = Harness(tmp_path, lock_check=broken)
    run = harness.manager.start("AindVrForaging", MANUAL)
    assert run.status == FAILED and "AccessDenied" in run.note
    assert harness.popen.calls == []


def test_exit_1_and_a_held_lock_from_the_subprocess(tmp_path):
    lines = ["Could not read the session table x: OSError: no route\n"]
    harness = Harness(tmp_path, popen=FakePopen(lines, code=1))
    run = harness.start(MANUAL)
    assert run.status == FAILED and run.exit_code == 1
    assert run.note == "Could not read the session table x: OSError: no route"
    held = cli_output("Another pass holds the run lock (host h, pid 1, started x, heartbeat y); exiting.")
    harness.popen.lines, harness.popen.code = held, 0
    assert harness.start(MANUAL).status == SKIPPED


def test_a_subprocess_that_cannot_start_is_a_failed_run(tmp_path):
    def popen(*args, **kwargs):
        raise FileNotFoundError("no python")

    harness = Harness(tmp_path, popen=popen)
    run = harness.start(MANUAL)
    assert run.status == FAILED and "no python" in run.note
    assert harness.manager.active("AindVrForaging") is None


def test_service_command_passes_workers(tmp_path):
    import dataclasses

    harness = Harness(tmp_path)
    manager = RunManager(
        harness.store, harness.platforms, harness.snapshots, data_dir=tmp_path / "d",
        worker_memory_gb=1.25,
    )  # fmt: skip
    command = manager.command(dataclasses.replace(harness.platform, workers=2))
    assert command[command.index("--workers") + 1] == "2"
    assert command[command.index("--worker-memory-gb") + 1] == "1.25"
    pinned = dataclasses.replace(harness.platform, workers=2, run_args=("--workers", "3"))
    assert manager.command(pinned).count("--workers") == 1


def test_log_parser_lists_a_session_stopped_for_memory_for_retry():
    parser = LogParser()
    for line in cli_output(
        "1 sessions pending (1 in the table, 0 already processed); processing 1.",
        "s1 runner-error: stopped at 1.25 GB; its error results are not cached. seconds=12.0 peak_rss_mb=1300",
    ):
        parser.feed(line)
    assert parser.runner_errors == ["s1"] and parser.failing == ["s1"]
    assert parser.reasons == {"s1": "runner error: stopped at 1.25 GB; its error results are not cached."}


def test_log_parser_reads_an_unsupported_line_with_measurements():
    parser = LogParser()
    parser.feed(cli_output("unsupported: s2 0.5.0 seconds=3.1 peak_rss_mb=180")[0])
    assert parser.unsupported == {"s2": "0.5.0"} and parser.done == 1


class _Stubborn:
    """A ``qc-runner run`` that ignores SIGTERM until it is killed."""

    pid = 4242

    def __init__(self, honours_term: bool):
        self.honours_term = honours_term
        self.signals: list[str] = []

    def poll(self):
        return None if not self.signals or self.signals == ["term"] and not self.honours_term else -15

    def terminate(self):
        self.signals.append("term")

    def kill(self):
        self.signals.append("kill")

    def wait(self, timeout=None):
        import subprocess

        if self.signals == ["term"] and not self.honours_term:
            raise subprocess.TimeoutExpired("qc-runner", timeout)
        return -15


def test_a_run_is_stopped_with_sigterm_first(monkeypatch):
    from qc_runner.service import runs

    class Child:
        killed = False

        def kill(self):
            self.killed = True

    looked_up = []
    children = [Child()]

    def descendants(pid):
        looked_up.append(list(process.signals))
        return children

    monkeypatch.setattr(runs, "_descendants", descendants)
    process = _Stubborn(honours_term=True)

    RunManager._kill(process)

    assert process.signals == ["term"]
    assert looked_up == [[]]  # looked up before SIGTERM (on Windows terminate() kills the run at once)
    assert children[0].killed  # one still alive after the wait is killed


def test_a_run_ignoring_sigterm_is_killed_with_its_session_processes(monkeypatch):
    from qc_runner.service import runs

    class Child:
        killed = False

        def kill(self):
            self.killed = True

    children = [Child(), Child()]
    monkeypatch.setattr(runs, "TERM_GRACE", 0.1)
    monkeypatch.setattr(runs, "_descendants", lambda pid: children if pid == 4242 else [])
    process = _Stubborn(honours_term=False)

    RunManager._kill(process)

    assert process.signals == ["term", "kill"]
    assert all(child.killed for child in children)


def test_session_processes_are_killed_even_if_the_killed_run_does_not_end(monkeypatch):
    import subprocess

    from qc_runner.service import runs

    class Child:
        killed = False

        def kill(self):
            self.killed = True

    class Unkillable(_Stubborn):
        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired("qc-runner", timeout)

    children = [Child()]
    monkeypatch.setattr(runs, "TERM_GRACE", 0.1)
    monkeypatch.setattr(runs, "_descendants", lambda pid: children)
    process = Unkillable(honours_term=False)

    RunManager._kill(process)  # the final wait times out: logged, not raised

    assert process.signals == ["term", "kill"]
    assert children[0].killed


def test_the_real_python_is_the_default(tmp_path):
    harness = Harness(tmp_path)
    manager = RunManager(harness.store, harness.platforms, harness.snapshots, data_dir=tmp_path / "d")
    assert manager.command(harness.platform)[:4] == [sys.executable, "-m", "qc_runner.cli", "run"]


# Fix round 1.


def test_a_fresh_deployment_starts_a_pass_with_a_clock_that_moves(tmp_path):
    harness = Harness(tmp_path)
    start = datetime.datetime(2026, 12, 20, 10, 0, tzinfo=datetime.UTC)
    calls = [0]

    def clock():  # a real clock moves between two reads
        calls[0] += 1
        return start + calls[0] * datetime.timedelta(microseconds=7)

    scheduler = Scheduler(harness.manager, harness.platforms, every=15 * MINUTES, tz=datetime.UTC, clock=clock)
    [run] = scheduler.tick()
    harness.manager.wait(run.id, 10)
    assert len(harness.popen.calls) == 1


def test_queued_sessions_leave_the_queue_when_a_pass_processes_them(tmp_path):
    lines = cli_output(
        "2 sessions pending (2 in the table, 0 already processed); processing 2.",
        "q1 passed passed=1 failed=0 warning=0 skipped=0 error=0",
        "q2 error passed=0 failed=0 warning=0 skipped=0 error=1",
    ) + ["2026-01-02 02:00:05,000 ERROR qc_runner.cli: q3 runner-error: could not process the session.\n"]
    harness = Harness(tmp_path, popen=FakePopen(lines))
    harness.store.queue("AindVrForaging", ["q1", "q2", "q3", "q4"])
    harness.start(MANUAL)
    # q1 passed, q2 was cached as an error: both done. q3 (runner error) and q4 (not reached) stay queued.
    assert sorted(harness.store.queued("AindVrForaging")) == ["q3", "q4"]


def test_old_runs_are_pruned_with_their_files(tmp_path):
    from qc_runner.service.store import RUNS_KEPT, now

    harness = Harness(tmp_path)
    old = harness.store.create_run(
        "AindVrForaging", MANUAL, status=FINISHED, started=now() - RUNS_KEPT - MINUTES, ended=now() - RUNS_KEPT
    )
    for path in (
        tmp_path / "data" / "logs" / f"run-{old.id}.log",
        tmp_path / "data" / "retry" / f"run-{old.id}.ids",
        tmp_path / "data" / "retry" / f"run-{old.id}.parquet",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    recent = harness.start(MANUAL)  # each run that ends prunes
    assert harness.store.run(old.id) is None and harness.store.run(recent.id) is not None
    assert not list((tmp_path / "data" / "retry").glob(f"run-{old.id}.*"))
    assert not (tmp_path / "data" / "logs" / f"run-{old.id}.log").exists()
    assert (tmp_path / "data" / "logs" / f"run-{recent.id}.log").exists()


def test_runs_ended_since_filters_in_sql_and_skips_the_log(tmp_path):
    from qc_runner.service.store import now

    store = Store(tmp_path / "state.sqlite")
    store.create_run("p", MANUAL, status=FINISHED, ended=now() - 60 * MINUTES, log_tail="old")
    new = store.create_run("p", MANUAL, status=FINISHED, ended=now(), log_tail="a long log")
    [found] = store.runs_ended_since("p", now() - 5 * MINUTES)
    assert found.id == new.id and found.log_tail == ""


def test_a_repeated_failed_start_updates_one_row(tmp_path):
    def broken(platform):
        raise PermissionError("AccessDenied")

    harness = Harness(tmp_path, lock_check=broken)
    first = harness.manager.start("AindVrForaging", SCHEDULED)
    second = harness.manager.start("AindVrForaging", SCHEDULED)
    third = harness.manager.start("AindVrForaging", SCHEDULED)
    [row_] = harness.store.runs("AindVrForaging")
    assert first.id == second.id == third.id == row_.id
    assert row_.status == FAILED and row_.attempts == 3 and row_.ended >= first.ended
    # A manual start, or a different failure, is a row of its own.
    harness.manager.start("AindVrForaging", MANUAL)
    assert len(harness.store.runs("AindVrForaging")) == 2
