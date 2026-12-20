"""Starting runs: the subprocess command lines, the run lock, the log parsing, and the nightly scheduler."""

import datetime
import json
import sys
import threading

import pyarrow.parquet as pq
import pytest
from service_fakes import FakeNotifier, FakePopen, cli_output, day, platform, row, snapshot

from qc_runner.lock import LocalStore, RunLock
from qc_runner.service.events import Events
from qc_runner.service.runs import (
    SKIPPED_NOTE,
    Busy,
    LogParser,
    NothingToRetry,
    RunManager,
    Scheduler,
    lock_holder,
)
from qc_runner.service.stats import Snapshots
from qc_runner.service.store import FAILED, FINISHED, MANUAL, NIGHTLY, RETRY, SKIPPED, Store

RUN_OUTPUT = [
    "2026-01-02 02:00:00,000 INFO qc_runner.cli: Platform vr-foraging (VR Foraging).\n",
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
        self.notifier = FakeNotifier()
        self.events = Events(self.store, self.platforms, {self.platform.id: self.notifier})
        self.snapshots = Snapshots(self.platforms, loader=lambda p: snapshot(rows))
        self.popen = popen or FakePopen(RUN_OUTPUT)
        self.manager = RunManager(
            self.store,
            self.platforms,
            self.events,
            self.snapshots,
            data_dir=tmp_path / "data",
            platforms_path=tmp_path / "platforms.yaml",
            dry_run=dry_run,
            max_runtime_hours=20,
            python="python",
            popen=self.popen,
            lock_check=lock_check or (lambda p: None),
            link=lambda p, r: f"http://runner.internal/p/{p}/runs/{r}",
        )

    def start(self, trigger):
        run = self.manager.start(self.platform.id, trigger)
        self.manager.wait(run.id, 10)
        return self.store.run(run.id)


def test_run_now_starts_qc_runner_run_with_the_platform_args(tmp_path):
    harness = Harness(tmp_path)
    harness.store.queue("vr-foraging", ["q2", "q1"])
    run = harness.start(MANUAL)
    command, kwargs = harness.popen.calls[0]
    assert command == [
        "python", "-m", "qc_runner.cli", "run", "--pipeline", "vr_foraging",
        "--session-table", str(tmp_path / "session.parquet"), "--output", str(tmp_path / "out"),
        "--mount", f"s3://aind-open-data/={tmp_path / 'raw'}",
        "--platforms", str(tmp_path / "platforms.yaml"), "--platform", "vr-foraging", "--workers", "1",
        "--max-runtime", "20", "--retry-file", str(tmp_path / "data" / "retry" / "run-1.ids"),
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
    [message] = harness.notifier.sent
    assert "1 runner errors" in message.title and message.ids == ["s3", "s4"]


def test_retry_runs_only_the_failing_sessions(tmp_path):
    rows = [row("s3", "1.3.2", day(3)), row("s4", "1.2.0", day(4)), row("other", "1.3.2", day(5))]
    harness = Harness(tmp_path, rows=rows)
    with pytest.raises(NothingToRetry):
        harness.manager.start("vr-foraging", RETRY)
    harness.start(MANUAL)  # leaves s3 and s4 failing
    assert harness.manager.retry_ids("vr-foraging") == ["s3", "s4"]
    harness.popen.lines = []
    run = harness.start(RETRY)
    command = harness.popen.calls[-1][0]
    table = command[command.index("--session-table") + 1]
    assert table == str(tmp_path / "data" / "retry" / f"run-{run.id}.parquet")
    ids = command[command.index("--retry-file") + 1]
    assert open(ids).read().split() == ["s3", "s4"]
    written = pq.read_table(table).to_pylist()
    assert sorted(item["session_id"] for item in written) == ["s3", "s4"]
    # The platform finds its sessions in the metadata DB (no version column): the retry run infers unknown versions.
    assert "dataset_version" not in written[0]
    assert run.trigger == RETRY and run.failing_ids == []
    assert harness.manager.retry_ids("vr-foraging") == []


def test_dry_run_mode_adds_dry_run(tmp_path):
    harness = Harness(tmp_path, dry_run=True, popen=FakePopen(["3 sessions pending; listing 3.\n"]))
    run = harness.start(MANUAL)
    assert harness.popen.calls[0][0][-1] == "--dry-run"
    assert run.dry_run and run.pending == 3


def test_a_manual_run_while_one_goes_is_refused_and_a_nightly_one_skipped(tmp_path):
    gate = threading.Event()
    harness = Harness(tmp_path, popen=FakePopen(RUN_OUTPUT, gate=gate))
    first = harness.manager.start("vr-foraging", MANUAL)
    assert harness.manager.active("vr-foraging").id == first.id
    with pytest.raises(Busy):
        harness.manager.start("vr-foraging", MANUAL)
    skipped = harness.manager.start("vr-foraging", NIGHTLY)
    assert skipped.status == SKIPPED and skipped.note == SKIPPED_NOTE
    gate.set()
    harness.manager.wait(first.id, 10)
    assert harness.manager.active("vr-foraging") is None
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


def test_the_scheduler_skips_the_nightly_run_while_the_lock_is_held(tmp_path):
    harness = Harness(tmp_path, lock_check=lock_holder)
    _hold_lock(tmp_path)
    now = [datetime.datetime(2026, 12, 19, 23, 0, tzinfo=datetime.UTC)]
    scheduler = Scheduler(harness.manager, harness.platforms, tz=datetime.UTC, clock=lambda: now[0])
    assert scheduler.due("vr-foraging") == datetime.datetime(2026, 12, 20, 2, 0, tzinfo=datetime.UTC)
    assert scheduler.tick() == []
    now[0] = datetime.datetime(2026, 12, 20, 2, 0, 20, tzinfo=datetime.UTC)
    [run] = scheduler.tick()
    assert run.status == SKIPPED and run.trigger == NIGHTLY and run.note == "Skipped: previous run still going"
    assert harness.popen.calls == []
    assert scheduler.due("vr-foraging") == datetime.datetime(2026, 12, 21, 2, 0, tzinfo=datetime.UTC)
    assert scheduler.tick() == []
    [message] = harness.notifier.sent
    assert "could not start" in message.title


def test_the_scheduler_starts_the_nightly_run_when_the_lock_is_free(tmp_path):
    harness = Harness(tmp_path, lock_check=lock_holder)
    now = [datetime.datetime(2026, 12, 20, 1, 59, tzinfo=datetime.UTC)]
    scheduler = Scheduler(harness.manager, harness.platforms, tz=datetime.UTC, clock=lambda: now[0])
    scheduler.due("vr-foraging")
    now[0] = datetime.datetime(2026, 12, 20, 2, 0, 5, tzinfo=datetime.UTC)
    [run] = scheduler.tick()
    harness.manager.wait(run.id, 10)
    assert harness.store.run(run.id).trigger == NIGHTLY
    assert len(harness.popen.calls) == 1


def test_a_lock_that_cannot_be_read_is_a_failed_run(tmp_path):
    def broken(platform):
        raise PermissionError("AccessDenied")

    harness = Harness(tmp_path, lock_check=broken)
    run = harness.manager.start("vr-foraging", MANUAL)
    assert run.status == FAILED and "AccessDenied" in run.note
    assert harness.popen.calls == []
    assert len(harness.notifier.sent) == 1


def test_exit_1_and_a_held_lock_from_the_subprocess(tmp_path):
    lines = ["Could not read the session table x: OSError: no route\n"]
    harness = Harness(tmp_path, popen=FakePopen(lines, code=1))
    run = harness.start(MANUAL)
    assert run.status == FAILED and run.exit_code == 1
    assert run.note == "Could not read the session table x: OSError: no route"
    held = cli_output("Another pass holds the run lock (host h, pid 1, started x, heartbeat y); exiting.")
    harness.popen.lines, harness.popen.code = held, 0
    assert harness.start(MANUAL).status == SKIPPED
    assert [m.title.split(": ")[1] for m in harness.notifier.sent] == ["run 1 could not start or was stopped"] + [
        "run 2 could not start or was stopped"
    ]


def test_a_subprocess_that_cannot_start_is_a_failed_run(tmp_path):
    def popen(*args, **kwargs):
        raise FileNotFoundError("no python")

    harness = Harness(tmp_path, popen=popen)
    run = harness.start(MANUAL)
    assert run.status == FAILED and "no python" in run.note
    assert harness.manager.active("vr-foraging") is None


def test_the_daily_summary_follows_a_nightly_run(tmp_path):
    harness = Harness(
        tmp_path, popen=FakePopen(cli_output("0 sessions pending (1 in the table, 1 already processed); processing 0."))
    )
    harness.store.set_toggles("vr-foraging", ["daily_summary"])
    harness.start(NIGHTLY)
    [message] = harness.notifier.sent
    assert "daily summary" in message.title


def test_service_command_passes_workers(tmp_path):
    import dataclasses

    harness = Harness(tmp_path)
    manager = RunManager(
        harness.store, harness.platforms, harness.events, harness.snapshots, data_dir=tmp_path / "d",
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
    manager = RunManager(harness.store, harness.platforms, harness.events, harness.snapshots, data_dir=tmp_path / "d")
    assert manager.command(harness.platform)[:4] == [sys.executable, "-m", "qc_runner.cli", "run"]
