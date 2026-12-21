import importlib.metadata

import pytest

from qc_runner import pipelines
from qc_runner.cli import main

REQUIRED = ["--session-table", "table.parquet", "--output", "out"]


def fake_run_qc(session, output):
    return None


class FakeEntryPoint:
    def __init__(self, name, target):
        self.name = name
        self.group = pipelines.ENTRY_POINT_GROUP
        self._target = target

    def load(self):
        return self._target


@pytest.fixture
def fake_registry(monkeypatch):
    """Replaces the installed entry points with the given ones (by name)."""

    def install(entries):
        def entry_points(*, group=None, **kwargs):
            assert group == pipelines.ENTRY_POINT_GROUP
            return [FakeEntryPoint(name, target) for name, target in entries.items()]

        monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)

    return install


def test_load_pipelines_finds_registered(fake_registry):
    fake_registry({"fake": fake_run_qc})

    found = pipelines.load_pipelines()

    assert found == {"fake": fake_run_qc}


def test_load_pipelines_empty_when_none_registered(fake_registry):
    fake_registry({})

    assert pipelines.load_pipelines() == {}


def test_cli_pipelines_prints_installed_names(fake_registry, capsys):
    fake_registry({"fake": fake_run_qc, "another": fake_run_qc})

    assert main(["pipelines"]) == 0

    assert capsys.readouterr().out.split() == ["another", "fake"]


def test_cli_pipelines_none_installed_exits_nonzero(fake_registry, capsys):
    fake_registry({})

    assert main(["pipelines"]) != 0

    assert "no pipelines" in capsys.readouterr().err.lower()


def test_cli_unknown_pipeline_exits_nonzero(fake_registry, capsys):
    fake_registry({"fake": fake_run_qc})

    code = main(["run", "--pipeline", "nope", *REQUIRED])

    assert code != 0
    err = capsys.readouterr().err
    assert "nope" in err
    assert "fake" in err


def test_cli_run_no_pipelines_installed_returns_2(fake_registry, capsys):
    fake_registry({})

    assert main(["run", "--pipeline", "nope", *REQUIRED]) == 2

    assert "no pipelines" in capsys.readouterr().err.lower()


def test_cli_run_without_pipeline_takes_the_registry_platform_pipeline(fake_registry, capsys):
    fake_registry({"fake": fake_run_qc})

    # The packaged registry's only platform runs vr_foraging, which is not installed here.
    assert main(["run"]) == 1
    assert "Unknown pipeline 'vr_foraging'" in capsys.readouterr().err


def test_cli_run_without_pipeline_or_platform_on_a_registry_of_several_fails(fake_registry, tmp_path, capsys):
    fake_registry({"fake": fake_run_qc})
    config = tmp_path / "platforms.yaml"
    config.write_text(
        "platforms:\n"
        "  - {id: one, name: One, pipeline: fake, output: o}\n"
        "  - {id: two, name: Two, pipeline: fake, output: o}\n",
        encoding="utf-8",
    )

    assert main(["run", "--platforms", str(config)]) == 1
    assert "--pipeline or --platform required" in capsys.readouterr().err


class BrokenEntryPoint(FakeEntryPoint):
    def load(self):
        raise ImportError("no module named 'missing_dependency'")


def test_broken_entry_point_is_left_out_and_logged(monkeypatch, caplog):
    def entry_points(*, group=None, **kwargs):
        return [FakeEntryPoint("fake", fake_run_qc), BrokenEntryPoint("broken", None)]

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)

    found, broken = pipelines.find_pipelines()

    assert found == {"fake": fake_run_qc}
    assert "broken" in caplog.text and "missing_dependency" in caplog.text
    assert broken == {"broken": "ImportError: no module named 'missing_dependency'"}


def test_cli_pipelines_lists_broken_entry_points(monkeypatch, capsys):
    discoveries = []

    def entry_points(*, group=None, **kwargs):
        discoveries.append(group)
        return [FakeEntryPoint("fake", fake_run_qc), BrokenEntryPoint("broken", None)]

    monkeypatch.setattr(importlib.metadata, "entry_points", entry_points)

    assert main(["pipelines"]) == 0

    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "fake"
    assert lines[1].startswith("broken") and "broken:" in lines[1] and "missing_dependency" in lines[1]
    assert len(discoveries) == 1, "the entry points are loaded in a single discovery pass"
