"""Fix round 1: a held lock reported by qc_runner.lock, start() off the lock, secrets, trusted hosts, re-run ids in a
file, notified versions, killed children, version ordering, load backoff and runs left going."""

import datetime
import io
import logging
import os
import subprocess
import sys
import threading
import time

import pytest
from fastapi.testclient import TestClient
from service_fakes import PINS, FakeNotifier, FakePopen, cached, day, platform, row, snapshot
from test_service_app import App
from test_service_runs import RUN_OUTPUT, Harness

from qc_runner import child
from qc_runner.cli import main
from qc_runner.lock import LocalStore, RunLock
from qc_runner.platforms import Notifications
from qc_runner.service import notify
from qc_runner.service.app import Settings, create_app
from qc_runner.service.events import Events
from qc_runner.service.notify import Message, Notifier, TeamsNotifier
from qc_runner.service.runs import Busy, LogParser, RunManager, left_running_note, running_qc_runner
from qc_runner.service.stats import Snapshots, older_runner
from qc_runner.service.store import FAILED, MANUAL, SKIPPED, Store

TESTS = os.path.dirname(__file__)
CLI_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"  # as qc_runner.cli.main configures logging


def _real_lock_lines(tmp_path) -> list[str]:
    """What the real qc_runner.lock logger writes when a pass finds the lock held, in the CLI's log format."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter(CLI_FORMAT))
    lock_logger = logging.getLogger("qc_runner.lock")
    lock_logger.addHandler(handler)
    old_level = lock_logger.level
    lock_logger.setLevel(logging.INFO)
    try:
        store = LocalStore(tmp_path / "held")
        assert RunLock(store, datetime.timedelta(hours=6)).acquire()
        assert not RunLock(store, datetime.timedelta(hours=6)).acquire()
    finally:
        lock_logger.removeHandler(handler)
        lock_logger.setLevel(old_level)
    lines = stream.getvalue().splitlines(keepends=True)
    assert lines and " INFO qc_runner.lock: Another pass holds the run lock" in lines[0]
    return lines


# 1. A held lock is logged by qc_runner.lock, not qc_runner.cli.


def test_the_parser_reads_the_real_lock_message(tmp_path):
    parser = LogParser()
    for line in _real_lock_lines(tmp_path):
        parser.feed(line)
    assert parser.lock_held


def test_a_pass_that_finds_the_lock_held_is_skipped_and_notified(tmp_path):
    lines = _real_lock_lines(tmp_path)
    harness = Harness(tmp_path, popen=FakePopen(lines, code=0))
    run = harness.start(MANUAL)
    assert run.status == SKIPPED and run.note == "Skipped: previous run still going"
    [message] = harness.notifier.sent
    assert "could not start or was stopped" in message.title


def test_a_real_qc_runner_run_with_the_lock_held_is_skipped(tmp_path, monkeypatch):
    """End to end: the real CLI in a subprocess, a lock held in the local output, no faked log line."""
    import pyarrow as pa
    import pyarrow.parquet as pq

    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [TESTS, os.environ.get("PYTHONPATH")])))
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results")
    table = tmp_path / "session.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "session_id": "s1",
                    "raw_s3_location": "s3://aind-open-data/s1",
                    "data_contract_version": "1",
                    "date": day(1),
                    "dataset_version": "1.3.2",
                }
            ]  # fmt: skip
        ),
        table,
    )
    config = tmp_path / "platforms.yaml"
    config.write_text(
        "platforms:\n  - id: vr-foraging\n    name: VR Foraging\n    session_table: x\n    pipeline: writes\n"
        "    output: x\n    version_column: dataset_version\n",
        encoding="utf-8",
    )
    vrf = platform(tmp_path, pipeline="writes", run_args=())
    assert RunLock(LocalStore(tmp_path / "out" / "cache"), datetime.timedelta(hours=6)).acquire()
    store = Store(tmp_path / "data" / "state.sqlite")
    notifier = FakeNotifier()
    manager = RunManager(
        store,
        {vrf.id: vrf},
        Events(store, {vrf.id: vrf}, {vrf.id: notifier}),
        Snapshots({vrf.id: vrf}, loader=lambda p: snapshot([])),
        data_dir=tmp_path / "data",
        platforms_path=config,
        lock_check=lambda p: None,  # the service's own check misses it; the pass itself finds the lock
    )
    run = manager.start(vrf.id, MANUAL)
    manager.wait(run.id, 120)
    run = store.run(run.id)
    assert run.status == SKIPPED, run.log_tail
    assert "qc_runner.lock: Another pass holds the run lock" in run.log_tail
    assert len(notifier.sent) == 1


# 2. start() does the slow work outside its lock.


def test_progress_does_not_wait_for_the_lock_check(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def slow_lock_check(platform):
        entered.set()
        release.wait(10)
        return None

    harness = Harness(tmp_path, lock_check=slow_lock_check)
    starter = threading.Thread(target=harness.manager.start, args=("vr-foraging", MANUAL))
    starter.start()
    assert entered.wait(5)
    began = time.monotonic()
    assert harness.manager.progress("vr-foraging") is None
    assert harness.manager.active("vr-foraging") is None
    assert time.monotonic() - began < 1
    with pytest.raises(Busy):  # the slot is reserved while the check runs
        harness.manager.start("vr-foraging", MANUAL)
    release.set()
    starter.join(10)
    harness.manager.wait(harness.store.last_run("vr-foraging").id, 10)
    assert len(harness.popen.calls) == 1


def test_a_slow_notification_does_not_block_progress(tmp_path):
    entered, release = threading.Event(), threading.Event()

    class SlowNotifier(FakeNotifier):
        def send(self, message):
            entered.set()
            release.wait(10)
            super().send(message)

    def broken(platform):
        raise PermissionError("AccessDenied")

    harness = Harness(tmp_path, lock_check=broken)
    harness.events.notifiers["vr-foraging"] = SlowNotifier()
    starter = threading.Thread(target=harness.manager.start, args=("vr-foraging", MANUAL))
    starter.start()
    assert entered.wait(5)
    began = time.monotonic()
    assert harness.manager.progress("vr-foraging") is None
    assert time.monotonic() - began < 1
    release.set()
    starter.join(10)
    assert harness.store.last_run("vr-foraging").status == FAILED


# 3. A malformed webhook URL never reaches the logs.


def test_a_malformed_webhook_url_is_never_logged(tmp_path, monkeypatch, caplog):
    secret = "htps//hooks.example/workflows/sig=TOPSECRET123"
    monkeypatch.setenv("TEST_TEAMS_WEBHOOK", secret)
    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path, notifications=Notifications("teams", "#qc", "TEST_TEAMS_WEBHOOK"))
    events = Events(store, {vrf.id: vrf})
    with caplog.at_level(logging.DEBUG):
        assert events.send(vrf.id, notify.test_message(vrf), "test") is False
    assert "TOPSECRET123" not in caplog.text and "hooks.example" not in caplog.text
    last = events.last(vrf.id)
    assert last["error"] == "The webhook URL in TEST_TEAMS_WEBHOOK is not a valid URL."
    assert TeamsNotifier("TEST_TEAMS_WEBHOOK").configured


def test_any_error_of_a_channel_is_caught_without_its_text(tmp_path, caplog):
    class Leaky(Notifier):
        configured = True

        def send(self, message):
            raise RuntimeError("https://hooks.example/LEAKED")

    store = Store(tmp_path / "state.sqlite")
    vrf = platform(tmp_path)
    events = Events(store, {vrf.id: vrf}, {vrf.id: Leaky()})
    with caplog.at_level(logging.DEBUG):
        assert events.send(vrf.id, Message("x"), "test") is False
    assert "LEAKED" not in caplog.text and "LEAKED" not in str(events.last(vrf.id))


# 4. Trusted hosts and framing.


def _client(tmp_path, **settings):
    vrf = platform(tmp_path)
    app = create_app(
        Settings(data_dir=tmp_path / "data", scheduler=False, **settings),
        platforms={vrf.id: vrf},
        loader=lambda p: snapshot([]),
        popen=FakePopen(),
        lock_check=lambda p: None,
        notifiers={vrf.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize(
    ("host", "status"),
    [
        ("127.0.0.1:8080", 200),
        ("localhost", 200),
        ("[::1]:8080", 200),
        ("qc.internal:8080", 200),  # the --public-url host
        ("vm-name", 200),  # an --allowed-host
        ("attacker.example", 400),  # DNS rebinding: a foreign name pointed at this address
        ("", 400),
    ],
)
def test_only_trusted_hosts_are_answered(tmp_path, host, status):
    client = _client(tmp_path, public_url="http://qc.internal:8080", allowed_hosts=("VM-Name",))
    response = client.get("/api/platforms", headers={"Host": host})
    assert response.status_code == status


def test_pages_cannot_be_framed(tmp_path):
    client = _client(tmp_path, allowed_hosts=("testserver",))
    response = client.get("/p/vr-foraging")
    assert response.headers["X-Frame-Options"] == "DENY"
    assert response.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert response.headers["X-Content-Type-Options"] == "nosniff"


# 5. Re-run ids go through a file; the CLI reads it.


def test_qc_runner_run_reads_a_retry_file(tmp_path, monkeypatch, capsys, caplog):
    import pyarrow as pa
    import pyarrow.parquet as pq

    monkeypatch.syspath_prepend(TESTS)
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results")
    table = tmp_path / "s.parquet"
    pq.write_table(
        pa.Table.from_pylist(
            [
                {
                    "session_id": "a",
                    "raw_s3_location": "s3://aind-open-data/a",
                    "data_contract_version": "1",
                    "date": day(1),
                }
            ]  # fmt: skip
        ),
        table,
    )
    ids = tmp_path / "ids"
    ids.write_text("a\n\nb\n", encoding="utf-8")
    args = ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(tmp_path / "o")]
    with caplog.at_level(logging.INFO):
        assert main([*args, "--retry-file", str(ids), "--retry", "a", "--dry-run"]) == 0
    assert "Read 2 session ids to re-run" in caplog.text
    assert "Cannot retry session(s) not in the session table: b." in caplog.text
    assert main([*args, "--retry-file", str(tmp_path / "missing"), "--dry-run"]) == 1
    assert "Could not read the --retry-file" in capsys.readouterr().err


# 6. A version is marked notified only once a message about it was sent.


def test_versions_are_marked_notified_only_after_a_send(tmp_path):
    app = App(tmp_path)
    app.notifier._configured = False
    app.data["rows"] = [*app.data["rows"], row("s-ancient", "0.1.0", day(1))]
    app.service.snapshots.load("vr-foraging", fresh=True)
    assert app.notifier.sent == []
    assert "0.1.0" not in app.service.store.notified_versions("vr-foraging")
    app.notifier._configured = True
    app.service.snapshots.load("vr-foraging", fresh=True)
    [message] = app.notifier.sent
    assert message.facts == {"0.1.0": "1 sessions"}
    assert "0.1.0" in app.service.store.notified_versions("vr-foraging")


# 7. The child does not get the webhook secret.


def test_the_child_environment_has_no_webhook(tmp_path, monkeypatch):
    monkeypatch.setenv("QC_RUNNER_VR_FORAGING_TEAMS_WEBHOOK", "https://hooks.example/secret")
    monkeypatch.setenv("QC_RUNNER_OTHER_TEAMS_WEBHOOK", "https://hooks.example/other")
    monkeypatch.setenv("AWS_PROFILE", "kept")
    harness = Harness(tmp_path)
    harness.start(MANUAL)
    env = harness.popen.calls[0][1]["env"]
    assert "QC_RUNNER_VR_FORAGING_TEAMS_WEBHOOK" not in env
    assert "QC_RUNNER_OTHER_TEAMS_WEBHOOK" not in env
    assert env["AWS_PROFILE"] == "kept" and env["PYTHONUNBUFFERED"] == "1"


# 8. A run whose output cannot be followed is killed.


def test_the_child_is_killed_when_reading_its_output_fails(tmp_path):
    harness = Harness(tmp_path, popen=FakePopen(RUN_OUTPUT, fail_after=2))
    run = harness.start(MANUAL)
    assert harness.popen.processes[0].killed
    assert run.status == FAILED and run.note.startswith("The run was stopped: OSError")
    assert harness.manager.active("vr-foraging") is None


# 9. Older means older: a rollback does not flag every session.


def test_older_runner_uses_version_order(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot(
        [row(name, "1.3.2", day(index)) for index, name in enumerate(["older", "same", "newer", "garbage", "dev"])],
        [
            cached("older", "0.5.0"),
            cached("same", "0.6.1"),
            cached("newer", "0.7.0"),
            cached("garbage", "not-a-version"),
            cached("dev", "0.6.1.dev3"),
        ],
    )
    older = older_runner(vrf, snap, "0.6.1")
    assert sorted(older.session_ids) == ["dev", "garbage", "older"]
    assert older_runner(vrf, snap, "0.5.0").session_ids == ["garbage"]  # rolled back: only the unreadable one


# 10. A failed load is kept and retried later, not on every request.


def test_a_failing_loader_backs_off(tmp_path):
    vrf = platform(tmp_path)
    calls = []

    def broken(p):
        calls.append(1)
        raise ConnectionError("offline")

    snapshots = Snapshots({vrf.id: vrf}, loader=broken)
    snapshots.load(vrf.id)
    for _ in range(5):
        failed = snapshots.get(vrf.id)
    while snapshots.loading(vrf.id):
        time.sleep(0.01)
    assert len(calls) == 1
    assert failed.error == "Could not read the sessions: offline"
    failed.loaded -= datetime.timedelta(minutes=2)  # past ERROR_RETRY
    snapshots.get(vrf.id)
    while snapshots.loading(vrf.id):
        time.sleep(0.01)
    assert len(calls) == 2


# 11. A run left going by a previous service is noted, and its process left to finish.


def test_left_running_note_without_a_live_process():
    assert left_running_note(None) == "The service stopped while the run was going."
    assert not running_qc_runner(None) and not running_qc_runner(os.getpid())


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="the process check reads /proc")
def test_left_running_note_names_a_live_qc_runner():
    process = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "-m", "qc_runner.cli", "run"])
    try:
        # Just after fork, /proc shows the parent's command line until the child execs.
        deadline = time.monotonic() + 10
        while not running_qc_runner(process.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert running_qc_runner(process.pid)
        assert f"pid {process.pid}) was left to finish" in left_running_note(process.pid)
    finally:
        process.kill()
        process.wait()
