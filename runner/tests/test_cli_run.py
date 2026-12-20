"""End-to-end tests of ``qc-runner run`` on a local session table, mount and output folder, with a fake pipeline."""

import datetime
import logging
import os
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from contraqctor.qc.results import RESULTS_FOLDER, read_manifest

from qc_runner import child, cli
from qc_runner.cli import main
from qc_runner.discover import processed_session_ids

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
    assert len(read_manifest(cache)["tables"]["sessions"]) == 2
    assert processed_session_ids(cache) == {"s1", "s2", "s3"}
    rows = {row["session_id"]: row for row in sessions(cache)}
    assert rows["s1"]["asset_name"] == "a_1"
    assert rows["s1"]["location"] == f"a_1/{RESULTS_FOLDER}"
    assert rows["s1"]["passed"] == 2 and rows["s1"]["failed"] == 1
    for day in (1, 2, 3):
        assert (out / f"a_{day}" / RESULTS_FOLDER / "results.json").exists()


def test_second_run_processes_nothing(run, out):
    assert run("--batch-size", "2") == 0
    manifest = read_manifest(out / "cache")

    assert run("--batch-size", "2") == 0

    assert read_manifest(out / "cache")["tables"] == manifest["tables"]


def test_retry_reruns_a_session_and_compaction_keeps_one_run(run, out):
    assert run() == 0
    cache = out / "cache"
    first = {row["session_id"]: row["run_id"] for row in sessions(cache)}

    assert run("--retry", "s2", "--compact-parts", "1") == 0

    assert len(read_manifest(cache)["tables"]["sessions"]) == 1
    rows = sessions(cache)
    assert sorted(row["session_id"] for row in rows) == ["s1", "s2", "s3"]
    latest = {row["session_id"]: row["run_id"] for row in rows}
    assert latest["s1"] == first["s1"]
    assert latest["s2"] != first["s2"]


def test_no_compaction_below_the_part_limit(run, out):
    assert run() == 0

    assert run("--retry", "s2") == 0

    cache = out / "cache"
    assert len(read_manifest(cache)["tables"]["sessions"]) == 2
    assert sorted(row["session_id"] for row in sessions(cache)) == ["s1", "s2", "s2", "s3"]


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

    assert not (out / "cache").exists()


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
