"""Final fix wave: retry runs of a platform without a version column, stopping the runs on shutdown, the run threads
pruned, the re-run queue kept after a failed run, stale flags and flags older than the report's period. Synthetic data
only."""

import dataclasses
import datetime
import json
import os
import threading

from fastapi.testclient import TestClient
from service_fakes import PINS, FakeNotifier, FakePopen, cached, day, platform, row, snapshot
from test_service_app import ORIGIN
from test_service_report import Rig, _clean, _flagged, at
from test_service_runs import RUN_OUTPUT, Harness

from qc_runner import child
from qc_runner.discover import processed_session_ids
from qc_runner.runner_errors import read_runner_errors
from qc_runner.service import runs
from qc_runner.service.app import Settings, create_app
from qc_runner.service.mcp_tools import CacheData, _empty_results, get_session
from qc_runner.service.report import NO_NEW_PROBLEMS
from qc_runner.service.store import FAILED, FINISHED, MANUAL, RETRY, RUNNING, SCHEDULED

TESTS = os.path.dirname(__file__)
UTC = datetime.UTC


# I1: a retry table carries the metadata versions, so a retry of a platform without a version column runs.


def test_retry_all_flagged_runs_the_flagged_sessions_end_to_end(tmp_path, monkeypatch):
    """The real ``qc-runner run`` in a subprocess, on a platform found in the metadata database (no version column, no
    version inference, as AindVrForaging): Retry all flagged processes the flagged sessions and clears their flags."""
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, [TESTS, os.environ.get("PYTHONPATH")])))
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results")
    config = tmp_path / "platforms.yaml"
    config.write_text(
        "platforms:\n  - id: AindVrForaging\n    name: VR Foraging\n    pipeline: writes\n    output: x\n"
        "    query: qc_runner.discover:query_metadata_db\n    supported_versions:\n"
        "      - {versions: '>=1.0', label: 'Yes', supported: true}\n"
        "      - {versions: '<1.0', label: 'No', supported: false}\n",
        encoding="utf-8",
    )
    vrf = platform(tmp_path, pipeline="writes", session_table=None, run_args=())
    assert vrf.version_column is None and vrf.version_inference is None
    rows = [row("s1", "1.3.2", day(1)), row("s2", "1.0.0", day(2)), row("s3", "1.4.0", day(3))]
    for item in rows:
        (tmp_path / "raw" / item.session_id).mkdir(parents=True)
    cache = tmp_path / "out" / "cache"
    cache.mkdir(parents=True)
    last = (datetime.datetime.now(UTC) - datetime.timedelta(hours=2)).isoformat()
    flags = {sid: {"attempts": 4, "last": last, "reason": "x", "flagged": True} for sid in ("s1", "s2")}
    (cache / "runner-errors.json").write_text(json.dumps(flags), encoding="utf-8")
    app = create_app(
        Settings(data_dir=tmp_path / "data", scheduler=False, platforms_path=config, allowed_hosts=("testserver",)),
        platforms={vrf.id: vrf},
        loader=lambda p: snapshot(rows, runner_errors=read_runner_errors(p.cache)),
        lock_check=lambda p: None,
        notifiers={vrf.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    service = app.state.service
    client = TestClient(app, follow_redirects=False)
    response = client.post("/p/AindVrForaging/flagged/retry", data={"csrf": service.csrf_token}, headers=ORIGIN)
    assert response.headers["location"] == "/p/AindVrForaging?note=flagged-retry-started"
    run = service.store.last_run("AindVrForaging")
    service.manager.wait(run.id, 120)
    run = service.store.run(run.id)
    assert run.trigger == RETRY and run.status == FINISHED, run.log_tail
    # The service follows the real CLI's lines (logged as qc_runner.cli, not __main__, under python -m).
    assert " INFO qc_runner.cli: " in run.log_tail
    assert run.sessions_processed == 2, run.log_tail
    assert processed_session_ids(cache) == {"s1", "s2"}
    assert read_runner_errors(str(cache)) == {}  # processed: their flags are gone


# I2: the service's shutdown stops a going run (SIGTERM), so the pass releases the S3 run lock.


class TermProcess:
    """A ``qc-runner run`` that goes until it gets SIGTERM, then releases its lock (here: a file) and ends."""

    pid = 4242

    def __init__(self, lock_file):
        self.lock_file = lock_file
        self.terminated = threading.Event()
        self.signals: list[str] = []
        self.stdout = self._read()

    def _read(self):
        yield "2026-01-02 02:00:00,000 INFO qc_runner.cli: started s1\n"
        self.terminated.wait(30)
        self.lock_file.unlink()  # what qc-runner run does on SIGTERM: its sessions killed, the lock released
        yield "2026-01-02 02:00:01,000 ERROR qc_runner.cli: Stopping the pass: SIGTERM received.\n"

    def poll(self):
        return 1 if self.terminated.is_set() else None

    def terminate(self):
        self.signals.append("SIGTERM")
        self.terminated.set()

    def kill(self):
        self.signals.append("SIGKILL")
        self.terminated.set()

    def wait(self, timeout=None):
        self.terminated.wait(timeout)
        return 1


def test_the_service_shutdown_stops_a_going_run_so_its_lock_is_released(tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "_descendants", lambda pid: [])  # the fake's pid is not a real process
    lock_file = tmp_path / "runner.lock"
    lock_file.write_text("{}")
    processes = []

    def popen(command, **kwargs):
        processes.append(TermProcess(lock_file))
        return processes[-1]

    vrf = platform(tmp_path)
    app = create_app(
        Settings(data_dir=tmp_path / "data", scheduler=False, allowed_hosts=("testserver",)),
        platforms={vrf.id: vrf},
        loader=lambda p: snapshot([]),
        popen=popen,
        lock_check=lambda p: None,
        notifiers={vrf.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    service = app.state.service
    with TestClient(app, follow_redirects=False):
        run = service.manager.start(vrf.id, MANUAL)
        assert service.store.run(run.id).status == RUNNING
    # The lifespan's end (the container stopping) stopped the run before returning.
    [process] = processes
    assert process.signals == ["SIGTERM"]
    assert not lock_file.exists()
    stopped = service.store.run(run.id)
    assert stopped.status == FAILED and "SIGTERM" in stopped.note
    assert service.manager.active(vrf.id) is None
    # Nothing starts once the service is stopping.
    assert service.manager.start(vrf.id, SCHEDULED) is None


# Minor 3: the run threads are dropped when the runs end.


def test_a_run_s_thread_is_dropped_when_it_ends(tmp_path):
    harness = Harness(tmp_path)
    run = harness.start(MANUAL)
    assert run.status == FINISHED
    assert harness.manager._threads == {}


# m2: the re-run queue is emptied only by a run that ended well.


def test_a_failed_run_leaves_the_sessions_it_logged_in_the_queue(tmp_path):
    harness = Harness(tmp_path, popen=FakePopen(RUN_OUTPUT, code=1))
    harness.store.queue("AindVrForaging", ["s1", "s2"])
    run = harness.start(MANUAL)
    assert run.status == FAILED
    assert set(harness.store.queued("AindVrForaging")) == {"s1", "s2"}  # logged, but maybe never appended

    harness = Harness(tmp_path / "ok", popen=FakePopen(RUN_OUTPUT, code=0))
    harness.store.queue("AindVrForaging", ["s1", "s2"])
    assert harness.start(MANUAL).status == FINISHED
    assert harness.store.queued("AindVrForaging") == {}


# m3: a session in the cache is not flagged any more (page, MCP, report).


def test_a_flagged_session_in_the_cache_is_not_flagged(tmp_path):
    when = datetime.datetime.now(UTC)
    errors = {"s-cached": _flagged(when), "s-flagged": _flagged(when)}
    snap = snapshot(
        [row("s-cached", "1.3.2", day(1)), row("s-flagged", "1.3.2", day(2))],
        [cached("s-cached")],
        runner_errors=errors,
    )
    assert list(snap.flagged) == ["s-flagged"]

    vrf = platform(tmp_path)
    app = create_app(
        Settings(data_dir=tmp_path / "data", scheduler=False, allowed_hosts=("testserver",)),
        platforms={vrf.id: vrf},
        loader=lambda p: snap,
        popen=FakePopen(),
        lock_check=lambda p: None,
        notifiers={vrf.id: FakeNotifier()},
        pins=lambda p: PINS,
    )
    service = app.state.service
    service.snapshots.load(vrf.id)
    assert [item["session_id"] for item in service.flagged(vrf, snap)] == ["s-flagged"]
    data = CacheData(sessions={}, results=_empty_results())
    assert get_session(vrf, data, snap, None, session_id="s-cached")["flagged"] is False  # MCP get_session
    assert get_session(vrf, data, snap, None, session_id="s-flagged")["flagged"] is True


# m1: a session flagged before the report's period is listed but is not new.


def test_a_session_flagged_before_the_period_does_not_send_a_report(tmp_path):
    notifier = FakeNotifier()
    errors = {"s-old": _flagged(at(10, 3))}  # flagged ten days before (the notifications were off, say)
    rig = Rig(tmp_path, notifier, make=lambda now: dataclasses.replace(_clean(now), runner_errors=dict(errors)))
    rig.tick(at(20, 8))
    assert notifier.sent == []
    stored = rig.store.report("AindVrForaging", datetime.date(2026, 12, 20))
    assert stored.skipped == NO_NEW_PROBLEMS and stored.report["flagged_ids"] == ["s-old"]

    errors["s-new"] = _flagged(at(21, 3))  # flagged in the period of the next report
    rig.tick(at(21, 8))
    [message] = notifier.sent
    assert message.id_groups["Flagged (repeated runner errors)"] == ["s-new", "s-old"]
