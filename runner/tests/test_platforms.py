"""The platforms config: loading, version rules and the unsupported-version filter of ``qc-runner run``."""

import dataclasses
import datetime
import logging
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from service_fakes import EXAMPLE_REGISTRY

from qc_runner import child
from qc_runner.cli import main
from qc_runner.discover import SessionRow, read_session_table
from qc_runner.platforms import (
    PLATFORMS_FILE_ENV,
    ConfigError,
    config_path,
    filter_supported,
    load_object,
    load_platforms,
    minor_of,
    platform_for,
    release_of,
)

UTC = datetime.UTC
TESTS = Path(__file__).parent


@pytest.fixture(autouse=True)
def fake_pipelines(monkeypatch):
    monkeypatch.syspath_prepend(str(TESTS))
    monkeypatch.setenv(child.EXTRA_PIPELINES_ENV, "writes=fake_pipelines:writes_results")


# The version counts of the real VR Foraging session table, by full version string.
REAL_COUNTS = {
    "0.2.0": 16, "0.3.0": 660, "0.4.0": 1145, "0.5.1": 381, "0.5.2": 1351, "0.6.0": 12, "0.6.0-rc1": 95,
    "0.6.0-rc13": 3, "0.6.0-rc2": 142, "0.6.1": 414, "0.6.1-rc1": 18, "0.6.1-rc2": 10, "0.6.1-rc3": 43, "0.6.2": 74,
    "0.6.2-rc1": 36, "0.6.3": 655, "0.6.3-rc1": 1, "0.6.4": 233, "0.6.4-rc1": 14, "0.6.4-rc2": 1, "0.6.5": 124,
    "0.6.5-rc0": 11, "0.6.7": 535, "0.6.8": 63, "0.6.9": 18, "1.0.0": 146, "1.0.0-rc6": 2, "1.1.0": 258, "1.1.1": 2,
    "1.1.1-rc2": 6, "1.1.2": 414, "1.2.0": 39, "1.2.0-rc1": 2, "1.2.0-rc2": 4, "1.2.1": 361, "1.2.2": 192,
    "1.2.2-rc1": 6, "1.2.3": 1, "1.2.4": 35, "1.2.5": 36, "1.2.6": 161, "1.2.7": 180, "1.3.0": 243, "1.3.1": 29,
    "1.3.2": 182, "1.3.3": 2, "1.3.4": 135, "1.3.6": 321, "1.3.7": 1, "1.4.0": 2,
}  # fmt: skip


def test_the_example_registry_has_vr_foraging_with_the_brief_rules():
    platforms = load_platforms(EXAMPLE_REGISTRY)
    assert list(platforms) == ["AindVrForaging"]
    vrf = platforms["AindVrForaging"]
    assert vrf.name == "AindVrForaging"
    assert vrf.pipeline == "vr_foraging"
    assert vrf.version_column is None
    assert vrf.query == "qc_runner.discover:query_metadata_db"
    assert vrf.session_table is None
    # The metadata filter, passed verbatim: raw VR Foraging sessions from 1.0.0 on (a "." keeps commit hashes out).
    assert vrf.query_filter == {
        "data_description.data_level": "raw",
        "acquisition.acquisition_type": "AindVrForaging",
        "acquisition.data_streams.code": {
            "$elemMatch": {"name": "aind-behavior-vr-foraging", "version": {"$gte": "1.0.0", "$regex": "\\."}}
        },
    }
    assert vrf.metadata_db == "metadata_index_v2"
    assert vrf.version_code_name == "aind-behavior-vr-foraging"
    # Sessions with no version in the metadata are not run, so no inference. Were it set, this is the path: the
    # package's ContractVersions object is ``data_contract.versions`` (there is no ``versions`` module).
    assert vrf.version_inference is None
    assert callable(load_object("aind_behavior_vr_foraging.data_contract:versions.infer_version"))
    assert vrf.workers == 1
    assert "--max-runtime" not in vrf.run_args
    assert vrf.mounts == {"s3://aind-open-data/": "/mnt/aind-open-data"}
    assert vrf.cache == "s3://aind-scratch-data/vr-foraging/contraqctor-qc/cache"
    assert [(str(rule.versions), rule.label, rule.supported) for rule in vrf.rules] == [
        (">=1.0", "Yes", True),
        ("<1.0", "No (before 1.0)", False),
    ]
    assert vrf.notifications.channel == "teams"
    assert vrf.notifications.webhook_env == "QC_RUNNER_TEAMS_WEBHOOK"


@pytest.mark.parametrize(
    ("version", "label", "supported"),
    [
        ("1.4.0", "Yes", True),
        ("1.0.0-rc6", "Yes", True),
        ("1.0.0", "Yes", True),
        ("0.6.3", "No (before 1.0)", False),
        ("0.6.0-rc1", "No (before 1.0)", False),
        ("0.5.2", "No (before 1.0)", False),
        ("0.2.0", "No (before 1.0)", False),
        # No version and no version_inference: not run.
        (None, "Unknown", False),
        # A version string that is not a PEP 440 version (a commit hash) is never supported; discovery turns such
        # strings into None, so the child infers the version from the session instead.
        ("not a version", "Unknown", False),
        ("c4a1" + "0" * 36, "Unknown", False),
    ],
)
def test_version_rules_match_the_release_part(version, label, supported):
    vrf = load_platforms(EXAMPLE_REGISTRY)["AindVrForaging"]
    assert vrf.label(version) == label
    assert vrf.is_supported(version) is supported


def test_unknown_versions_are_supported_only_with_version_inference():
    vrf = load_platforms(EXAMPLE_REGISTRY)["AindVrForaging"]
    inferring = dataclasses.replace(vrf, version_inference="fake_pipelines:infers_1_3_6")
    assert not vrf.is_supported(None) and inferring.is_supported(None)
    assert not inferring.is_supported("c4a1" + "0" * 36)


def test_the_rules_leave_out_every_real_session_before_1_0():
    vrf = load_platforms(EXAMPLE_REGISTRY)["AindVrForaging"]
    unsupported = sum(count for version, count in REAL_COUNTS.items() if not vrf.is_supported(version))
    assert unsupported == 6055
    by_minor: dict[str, int] = {}
    for version, count in REAL_COUNTS.items():
        by_minor[minor_of(version)] = by_minor.get(minor_of(version), 0) + count
    assert by_minor == {
        "0.2": 16, "0.3": 660, "0.4": 1145, "0.5": 1732, "0.6": 2502,
        "1.0": 148, "1.1": 680, "1.2": 1017, "1.3": 913, "1.4": 2,
    }  # fmt: skip


def test_release_and_minor():
    assert release_of("0.6.0-rc13") == "0.6.0"
    assert minor_of("1") == "1.0"
    assert release_of("x") is None and minor_of(None) is None


def _config(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "platforms.yaml"
    path.write_text(body, encoding="utf-8")
    return path


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ("platforms: []", "non-empty"),
        ("platforms:\n  - id: a\n    name: A\n", "missing pipeline, output"),
        (
            "platforms:\n  - {id: a, name: A, session_table: t, pipeline: p, output: o, mount: nope}\n",
            "mount",
        ),
        (
            "platforms:\n  - {id: a, name: A, pipeline: p, output: o, workers: 0}\n",
            "workers",
        ),
        (
            "platforms:\n  - id: a\n    name: A\n    session_table: t\n    pipeline: p\n    output: o\n"
            "    supported_versions: [{versions: '>>1', label: x}]\n",
            "supported_versions[0]",
        ),
        (
            "platforms:\n  - {id: a, name: A, session_table: t, pipeline: p, output: o}\n"
            "  - {id: a, name: B, session_table: t, pipeline: p, output: o}\n",
            "listed twice",
        ),
    ],
)
def test_invalid_configs_are_reported(tmp_path, body, message):
    with pytest.raises(ConfigError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_platforms(_config(tmp_path, body))


def test_the_config_comes_from_the_environment(tmp_path, monkeypatch):
    path = _config(tmp_path, "platforms:\n  - {id: x, name: X, session_table: t, pipeline: p, output: o}\n")
    monkeypatch.setenv(PLATFORMS_FILE_ENV, str(path))
    assert list(load_platforms()) == ["x"]


def test_a_registry_entry_needs_no_session_table_and_defaults_its_webhook_variable(tmp_path):
    path = _config(tmp_path, "platforms:\n  - {id: my-rig, name: X, pipeline: p, output: o}\n")
    entry = load_platforms(path)["my-rig"]
    assert entry.session_table is None
    assert entry.notifications.webhook_env == "QC_RUNNER_TEAMS_WEBHOOK"


def test_a_registry_query_filter_is_a_mapping_or_json_and_old_keys_are_refused(tmp_path):
    entry = "platforms:\n  - {id: a, name: A, pipeline: p, output: o, query_filter: %s}\n"
    as_json = load_platforms(_config(tmp_path, entry % '\'{"x": {"$gte": "1"}}\''))["a"]
    assert as_json.query_filter == {"x": {"$gte": "1"}}
    as_mapping = load_platforms(_config(tmp_path, entry % "{x: 1}"))["a"]
    assert as_mapping.query_filter == {"x": 1}
    for bad, message in (("'{oops'", "query_filter: not valid JSON"), ("'[1]'", "expected a JSON object")):
        with pytest.raises(ConfigError, match=message):
            load_platforms(_config(tmp_path, entry % bad))
    for key in ("min_version: '1.0.0'", "acquisition_type: X"):
        old = f"platforms:\n  - {{id: a, name: A, pipeline: p, output: o, {key}}}\n"
        with pytest.raises(ConfigError, match="query_filter"):
            load_platforms(_config(tmp_path, old))


def test_platform_for_prefers_the_session_table():
    platforms = load_platforms(EXAMPLE_REGISTRY)
    vrf = platforms["AindVrForaging"]
    assert platform_for(platforms, "vr_foraging") is vrf
    assert platform_for(platforms, "vr_foraging", "elsewhere.parquet") is vrf
    assert platform_for(platforms, "other") is None


def _row(session_id: str, version: str | None) -> SessionRow:
    return SessionRow(session_id, f"s3://aind-open-data/{session_id}", session_id, None, None, version)


def test_filter_supported_splits_rows():
    vrf = load_platforms(EXAMPLE_REGISTRY)["AindVrForaging"]
    kept, left_out = filter_supported(vrf, [_row("a", "1.3.2"), _row("b", "0.5.2"), _row("c", None)])
    # c has no version and AindVrForaging infers none: left out too.
    assert [row.session_id for row in kept] == ["a"]
    assert [row.session_id for row in left_out] == ["b", "c"]


def _table(path: Path, versions: dict[str, str]) -> Path:
    rows = [
        {
            "session_id": session_id,
            "date": datetime.datetime(2026, 1, day + 1, tzinfo=UTC),
            "data_contract_version": "1.2.6",
            "dataset_version": version,
            "raw_s3_location": f"s3://aind-open-data/{session_id}",
        }
        for day, (session_id, version) in enumerate(versions.items())
    ]
    pq.write_table(pa.Table.from_pylist(rows), path)
    return path


def test_read_session_table_keeps_the_version_column(tmp_path):
    path = _table(tmp_path / "t.parquet", {"a": "1.3.2", "b": " "})
    rows = {row.session_id: row for row in read_session_table(str(path), "dataset_version")}
    assert rows["a"].version == "1.3.2"
    assert rows["b"].version is None
    assert {row.version for row in read_session_table(str(path))} == {None}
    with pytest.raises(RuntimeError, match="missing column"):
        read_session_table(str(path), "nope")


@pytest.fixture
def platform_config(tmp_path):
    return _config(
        tmp_path,
        "platforms:\n"
        "  - id: test\n    name: Test\n    session_table: t\n    pipeline: writes\n    output: o\n"
        "    version_column: dataset_version\n"
        "    supported_versions:\n"
        "      - {versions: '>=1.0', label: 'Yes', supported: true}\n"
        "      - {versions: '<1.0', label: 'No', supported: false}\n",
    )


def _dry_run(capsys, *extra: str) -> list[str]:
    capsys.readouterr()
    assert main(["run", *extra, "--dry-run"]) == 0
    return [line.split("\t")[0] for line in capsys.readouterr().out.splitlines()[1:]]


def test_run_leaves_out_unsupported_versions(tmp_path, platform_config, capsys, caplog):
    table = _table(tmp_path / "s.parquet", {"new": "1.3.2", "old": "0.5.2", "rc": "1.0.0-rc6"})
    common = [
        "--pipeline", "writes", "--session-table", str(table), "--output", str(tmp_path / "out"),
        "--mount", f"s3://aind-open-data/={tmp_path / 'raw'}", "--platforms", str(platform_config),
    ]  # fmt: skip
    with caplog.at_level(logging.INFO):
        assert _dry_run(capsys, *common) == ["rc", "new"]
    assert "Leaving out 1 pending sessions" in caplog.text
    assert _dry_run(capsys, *common, "--include-unsupported") == ["rc", "old", "new"]
    assert _dry_run(capsys, *common, "--retry", "old") == ["rc", "new"]
    assert _dry_run(capsys, *common, "--platform", "test") == ["rc", "new"]


def test_run_without_a_platform_runs_everything(tmp_path, capsys):
    table = _table(tmp_path / "s.parquet", {"new": "1.3.2", "old": "0.5.2"})
    args = ["--pipeline", "writes", "--session-table", str(table), "--output", str(tmp_path / "out")]
    args += ["--mount", f"s3://aind-open-data/={tmp_path / 'raw'}"]
    assert _dry_run(capsys, *args) == ["old", "new"]


def test_run_rejects_an_unknown_platform(tmp_path, platform_config, capsys):
    table = _table(tmp_path / "s.parquet", {"new": "1.3.2"})
    code = main(
        ["run", "--pipeline", "writes", "--session-table", str(table), "--output", str(tmp_path / "o")]
        + ["--platforms", str(platform_config), "--platform", "nope", "--dry-run"]
    )
    assert code == 1
    assert "Unknown platform 'nope'" in capsys.readouterr().err


def test_run_takes_the_platform_output_from_the_environment(tmp_path, platform_config, capsys, monkeypatch):
    table = _table(tmp_path / "s.parquet", {"new": "1.3.2"})
    args = ["--pipeline", "writes", "--session-table", str(table), "--platforms", str(platform_config)]
    args += ["--mount", f"s3://aind-open-data/={tmp_path / 'raw'}"]
    monkeypatch.setenv("QC_RUNNER_OUTPUT", str(tmp_path / "out"))
    assert _dry_run(capsys, *args) == ["new"]
    monkeypatch.setenv("QC_RUNNER_OUTPUT", "http://example.org/out")
    assert main(["run", *args, "--dry-run"]) == 1
    assert "QC_RUNNER_OUTPUT" in capsys.readouterr().err


def test_run_without_a_platform_needs_the_table_and_output(tmp_path, capsys):
    assert main(["run", "--pipeline", "writes", "--dry-run"]) == 1
    assert "--output and --session-table required" in capsys.readouterr().err


NO_REGISTRY = (
    "No platform registry: set QC_RUNNER_PLATFORMS_FILE or pass --platforms "
    "(example: runner/examples/platforms.vr-foraging.yaml)."
)


def test_config_path_without_a_file_or_the_variable_is_an_error_naming_the_variable(monkeypatch):
    monkeypatch.delenv("QC_RUNNER_PLATFORMS_FILE")
    with pytest.raises(ConfigError, match="QC_RUNNER_PLATFORMS_FILE") as raised:
        config_path()

    assert str(raised.value) == (
        "No platform registry: set QC_RUNNER_PLATFORMS_FILE or pass --platforms "
        "(example: runner/examples/platforms.vr-foraging.yaml)."
    )


def test_config_path_prefers_the_argument_over_the_variable(monkeypatch, tmp_path):
    monkeypatch.setenv("QC_RUNNER_PLATFORMS_FILE", str(tmp_path / "env.yaml"))

    assert config_path(tmp_path / "arg.yaml") == tmp_path / "arg.yaml"
    assert config_path() == tmp_path / "env.yaml"


def test_explicit_platform_uses_installed_defaults_and_accepts_yaml_override(monkeypatch):
    monkeypatch.delenv("QC_RUNNER_PLATFORMS_FILE")

    defaults = load_platforms(platform_id="AindVrForaging")["AindVrForaging"]
    example = load_platforms(EXAMPLE_REGISTRY, platform_id="AindVrForaging")["AindVrForaging"]

    assert defaults.query_filter == example.query_filter
    assert defaults.rules == example.rules
    assert defaults.output == "/tmp/vr-foraging-qc"

    with pytest.raises(ConfigError, match="No installed defaults"):
        load_platforms(platform_id="vr-foraging")

    monkeypatch.setenv("QC_RUNNER_PLATFORMS_FILE", str(EXAMPLE_REGISTRY))
    assert load_platforms(platform_id="AindVrForaging")["AindVrForaging"] == example


def test_the_cli_without_a_registry_exits_cleanly(capsys, monkeypatch):
    monkeypatch.delenv("QC_RUNNER_PLATFORMS_FILE")
    from qc_runner.cli import main

    assert main(["run"]) != 0

    assert capsys.readouterr().err.strip() == NO_REGISTRY


def test_the_cli_with_a_pipeline_but_no_registry_fails_and_runs_nothing(capsys, monkeypatch, tmp_path):
    monkeypatch.delenv("QC_RUNNER_PLATFORMS_FILE")
    from qc_runner.cli import main

    code = main(["run", "--pipeline", "vr_foraging", "--output", str(tmp_path / "out"), "--dry-run"])

    assert code != 0
    assert capsys.readouterr().err.strip() == NO_REGISTRY
    assert not (tmp_path / "out").exists()


def test_the_service_without_a_registry_exits_cleanly(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("QC_RUNNER_PLATFORMS_FILE")
    from qc_runner.service.__main__ import main

    assert main(["--data-dir", str(tmp_path), "--no-scheduler"]) == 1

    err = capsys.readouterr().err
    assert "QC_RUNNER_PLATFORMS_FILE" in err and "Traceback" not in err
