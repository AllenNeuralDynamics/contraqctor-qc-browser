import datetime
import os
import sys
import time
from pathlib import Path

import pytest
from contraqctor.qc.results import RESULTS_FOLDER, read_results

from qc_runner import child
from qc_runner.discover import SessionRow
from qc_runner.process import Processed, _write_error, process_session

TESTS = Path(__file__).parent
FAKES = {
    "writes": "writes_results",
    "raises": "raises",
    "exits": "exits",
    "nothing": "writes_nothing",
    "hangs": "hangs",
    "grandchild": "hangs_with_grandchild",
    "prints": "prints_and_writes",
    "allocates": "allocates",
}


@pytest.fixture(autouse=True)
def fake_pipelines(monkeypatch):
    """Makes the fake pipelines importable by the child process and registers them through the env var hook."""
    path = os.environ.get("PYTHONPATH")
    monkeypatch.setenv("PYTHONPATH", str(TESTS) if not path else os.pathsep.join([str(TESTS), path]))
    monkeypatch.setenv(
        child.EXTRA_PIPELINES_ENV, ",".join(f"{name}=fake_pipelines:{func}" for name, func in FAKES.items())
    )


@pytest.fixture
def row():
    return SessionRow(
        session_id="s1",
        raw_s3_location="s3://raw/841299_2026-05-07_19-32-56",
        asset_name="841299_2026-05-07_19-32-56",
        data_contract_version="0.6.0",
        date=None,
    )


@pytest.fixture
def session(tmp_path):
    folder = tmp_path / "session"
    folder.mkdir()
    return folder


def run(row, session, output_root, pipeline, timeout_s=60.0):
    return process_session(
        row, pipeline=pipeline, session_path=session, output_root=str(output_root), timeout_s=timeout_s
    )


def only_error(processed: Processed):
    assert processed.results.summary.error == 1
    assert len(processed.results.results) == 1
    entry = processed.results.results[0]
    assert entry.status == "error"
    assert entry.group == "runner"
    assert entry.suite == "qc_runner.process"
    assert entry.test == "process_session"
    return entry


def test_pipeline_results_are_read_back(row, session, tmp_path):
    out = tmp_path / "out"

    processed = run(row, session, out, "writes")

    assert processed.row == row
    assert processed.results.summary.passed == 2
    assert processed.results.summary.failed == 1
    assert processed.results.summary.error == 0
    folder = out / row.asset_name
    assert Path(processed.location) == folder
    assert (folder / "results.json").exists()
    assert not (folder / RESULTS_FOLDER).exists()
    assert read_results(folder) == processed.results


def test_url_output_root_is_written_through_upath(row, session, tmp_path):
    out = tmp_path / "out"
    root = out.as_uri()

    processed = run(row, session, root, "writes")

    assert processed.results.summary.passed == 2
    assert processed.location.startswith("file://")
    assert processed.location.endswith(f"/{row.asset_name}")
    assert (out / row.asset_name / "results.json").exists()


def test_raising_pipeline_gives_an_error_with_the_exception(row, session, tmp_path):
    processed = run(row, session, tmp_path / "out", "raises")

    entry = only_error(processed)
    assert "exit code 1" in entry.message
    assert "ValueError: the fake pipeline broke" in entry.message
    assert "Traceback" in entry.error.traceback
    assert "the fake pipeline broke" in entry.error.traceback


def test_nonzero_exit_gives_an_error_with_the_exit_code(row, session, tmp_path):
    processed = run(row, session, tmp_path / "out", "exits")

    assert "exit code 3" in only_error(processed).message


def test_unknown_pipeline_gives_an_error(row, session, tmp_path):
    entry = only_error(run(row, session, tmp_path / "out", "not-a-pipeline"))

    assert "not-a-pipeline" in entry.message


def test_pipeline_that_writes_nothing_gives_an_error(row, session, tmp_path):
    entry = only_error(run(row, session, tmp_path / "out", "nothing"))

    assert "no results" in entry.message


def test_error_results_are_written_directly_into_the_asset_folder(row, session, tmp_path):
    out = tmp_path / "out"

    processed = run(row, session, out, "raises")

    only_error(processed)
    folder = out / row.asset_name
    assert Path(processed.location) == folder
    assert (folder / "results.json").exists()
    assert not (folder / RESULTS_FOLDER).exists()


def test_stale_results_are_not_taken_for_new_ones(row, session, tmp_path):
    out = tmp_path / "out"
    folder = Path(run(row, session, out, "writes").location)
    stale = read_results(folder)
    stale.created -= datetime.timedelta(minutes=1)  # an earlier run, beyond the freshness tolerance
    (folder / "results.json").write_text(stale.model_dump_json(), encoding="utf-8")

    entry = only_error(run(row, session, out, "nothing"))

    assert "no results" in entry.message


def test_error_clears_stale_assets(row, session, tmp_path):
    out = tmp_path / "out"
    stale = out / row.asset_name / "assets" / "old.png"
    stale.parent.mkdir(parents=True)
    stale.write_bytes(b"old")

    only_error(run(row, session, out, "raises"))

    assert not stale.exists()


def test_hanging_pipeline_times_out(row, session, tmp_path):
    start = time.monotonic()

    processed = run(row, session, tmp_path / "out", "hangs", timeout_s=2)

    assert time.monotonic() - start < 30
    entry = only_error(processed)
    assert "timed out after 2 s" in entry.message
    assert processed.timed_out


@pytest.mark.skipif(sys.platform == "win32", reason="the process group is only killed on POSIX")
def test_timeout_kills_the_pipeline_children(row, session, tmp_path):
    processed = run(row, session, tmp_path / "out", "grandchild", timeout_s=2)

    assert "timed out" in only_error(processed).message
    ticks = session / "ticks"
    time.sleep(0.5)
    size = ticks.stat().st_size
    time.sleep(1.0)
    assert ticks.stat().st_size == size


def test_traceback_is_capped(row, session, tmp_path, monkeypatch):
    from qc_runner import process

    monkeypatch.setattr(process, "TRACEBACK_LIMIT", 100)

    entry = only_error(run(row, session, tmp_path / "out", "raises"))

    assert len(entry.error.traceback.encode()) <= 100 + len(process.TRUNCATED)
    assert "the fake pipeline broke" in entry.error.traceback


def test_child_extra_pipelines_override_entry_points(monkeypatch):
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "vr_foraging=fake_pipelines:raises")
    monkeypatch.syspath_prepend(str(TESTS))
    import fake_pipelines

    assert child.pipelines()["vr_foraging"] is fake_pipelines.raises


def test_child_rejects_a_malformed_hook(monkeypatch):
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "no-equals-sign")

    with pytest.raises(ValueError, match=child.EXTRA_PIPELINES_ENV):
        child.pipelines()


def test_freshness_allows_for_truncated_timestamps(tmp_path):
    from contraqctor.qc.base import Result, Status
    from contraqctor.qc.results import write_results

    from qc_runner.process import FRESHNESS_TOLERANCE, _fresh_results

    folder = write_results({"g": [Result(status=Status.PASSED, result=None, test_name="t", suite_name="S")]}, tmp_path)
    created = read_results(folder).created

    fresh, _ = _fresh_results(folder, created + datetime.timedelta(seconds=1))
    stale, reason = _fresh_results(folder, created + FRESHNESS_TOLERANCE + datetime.timedelta(seconds=1))

    assert FRESHNESS_TOLERANCE == datetime.timedelta(seconds=2)
    assert fresh is not None
    assert stale is None and "earlier run" in reason


UNSUPPORTED = ["--infer-version", "fake_pipelines:infers_0_5_0", "--platform", "vr-foraging"]


def test_child_exits_3_for_unsupported(session, tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(TESTS))
    output = tmp_path / "out"
    code = child.main([*UNSUPPORTED, "writes", str(session), str(output)])
    assert code == 3
    assert capsys.readouterr().out.splitlines() == ["QC-RUNNER-UNSUPPORTED 0.5.0"]
    assert not (output / "results.json").exists()


@pytest.mark.parametrize("inference", ["infers_1_3_6", "infers_nothing"])
def test_child_runs_a_supported_or_unknown_inferred_version(session, tmp_path, monkeypatch, inference):
    monkeypatch.syspath_prepend(str(TESTS))
    output = tmp_path / "out"
    args = ["--infer-version", f"fake_pipelines:{inference}", "--platform", "vr-foraging"]
    assert child.main([*args, "writes", str(session), str(output)]) == 0
    assert (output / "results.json").exists()


def test_an_unsupported_inferred_version_writes_no_results(row, session, tmp_path):
    processed = process_session(
        row,
        pipeline="writes",
        session_path=session,
        output_root=str(tmp_path / "out"),
        timeout_s=60.0,
        child_args=UNSUPPORTED,
    )
    assert processed.unsupported_version == "0.5.0"
    assert processed.results is None
    assert not (tmp_path / "out" / row.asset_name).exists()


def test_a_pipeline_exiting_3_without_the_marker_is_an_error(row, session, tmp_path):
    processed = run(row, session, tmp_path / "out", "exits")
    assert processed.unsupported_version is None
    only_error(processed)


def test_child_reports_a_registry_error_as_a_runner_error(session, tmp_path, monkeypatch, capsys):
    monkeypatch.syspath_prepend(str(TESTS))
    args = ["--infer-version", "fake_pipelines:infers_0_5_0", "--platform", "nope"]
    assert child.main([*args, "writes", str(session), str(tmp_path / "out")]) == child.RUNNER_SETUP_FAILED == 4
    assert "nope" in capsys.readouterr().err
    assert not (tmp_path / "out").exists()


def test_a_child_setup_failure_raises_and_writes_nothing(row, session, tmp_path):
    from qc_runner.process import ChildSetupError

    with pytest.raises(ChildSetupError, match="nope"):
        process_session(
            row,
            pipeline="writes",
            session_path=session,
            output_root=str(tmp_path / "out"),
            timeout_s=60.0,
            child_args=["--infer-version", "fake_pipelines:infers_0_5_0", "--platform", "nope"],
        )
    assert not (tmp_path / "out").exists()


def test_the_child_stdout_is_forwarded(row, session, tmp_path, capfd):
    run(row, session, tmp_path / "out", "prints")
    assert "hello from the pipeline" in capfd.readouterr().out


def _gone(pid: int) -> bool:
    import psutil

    try:
        return psutil.Process(pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def test_watchdog_stops_child_over_cap(row, session, tmp_path):
    import psutil

    before = {child.pid for child in psutil.Process().children(recursive=True)}
    start = time.monotonic()

    processed = process_session(
        row,
        pipeline="allocates",
        session_path=session,
        output_root=str(tmp_path / "out"),
        timeout_s=120.0,
        memory_cap_bytes=int(0.3 * 1024**3),
    )

    assert time.monotonic() - start < 60
    assert processed.stopped_for_memory and not processed.timed_out
    assert "stopped at 0.3 GB" in only_error(processed).message
    assert processed.peak_rss_bytes > 0.3 * 1024**3
    assert (tmp_path / "out" / row.asset_name / "results.json").exists()
    pids = [int(pid) for pid in (session / "pids").read_text().split()]
    deadline = time.monotonic() + 5
    while not all(_gone(pid) for pid in pids) and time.monotonic() < deadline:
        time.sleep(0.1)
    assert all(_gone(pid) for pid in pids)
    assert {child.pid for child in psutil.Process().children(recursive=True)} - before == set()


def test_a_session_under_the_cap_is_measured(row, session, tmp_path):
    processed = process_session(
        row,
        pipeline="writes",
        session_path=session,
        output_root=str(tmp_path / "out"),
        timeout_s=60.0,
        memory_cap_bytes=4 * 1024**3,
    )

    assert not processed.stopped_for_memory
    assert processed.results.summary.passed == 2
    assert processed.seconds > 0
    assert processed.peak_rss_bytes > 0


def test_child_asks_to_be_killed_first_on_oom(tmp_path, monkeypatch):
    target = tmp_path / "oom_score_adj"
    target.write_text("0")
    monkeypatch.setattr(child, "OOM_SCORE_ADJ", target)

    child.prefer_oom_kill()

    assert target.read_text() == "1000"
    monkeypatch.setattr(child, "OOM_SCORE_ADJ", tmp_path / "missing" / "oom_score_adj")
    child.prefer_oom_kill()  # no /proc (not Linux): nothing happens


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="oom_score_adj is Linux-only")
def test_the_session_child_runs_with_the_highest_oom_score_adj(row, session, tmp_path, monkeypatch):
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "probe=fake_pipelines:records_oom_score_adj")
    run(row, session, tmp_path / "out", "probe")
    assert (session / "oom_score_adj").read_text().strip() == "1000"


def test_cancel_kills_the_child_and_writes_nothing(row, session, tmp_path):
    import threading

    from qc_runner.process import Cancelled

    cancel = threading.Event()
    threading.Timer(1.0, cancel.set).start()
    start = time.monotonic()

    with pytest.raises(Cancelled):
        process_session(
            row,
            pipeline="hangs",
            session_path=session,
            output_root=str(tmp_path / "out"),
            timeout_s=120.0,
            cancel=cancel,
        )

    assert time.monotonic() - start < 10
    assert not (tmp_path / "out").exists()


def test_the_error_write_over_existing_assets_survives_refused_deletes(tmp_path, monkeypatch):
    """The runner's AWS role cannot delete: a re-run's error write keeps the old files and still succeeds."""
    folder = tmp_path / "out" / "asset"
    _write_error(str(folder), "first", "tb")
    assets = folder / "assets"
    assets.mkdir(exist_ok=True)
    (assets / "old.bin").write_bytes(b"old")
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        raise PermissionError("not authorized to perform: s3:DeleteObject")

    monkeypatch.setattr(Path, "unlink", refuse)
    try:
        _write_error(str(folder), "second", "tb")
    finally:
        monkeypatch.setattr(Path, "unlink", real_unlink)

    assert (assets / "old.bin").read_bytes() == b"old"
    assert "second" in str(read_results(str(folder)))
