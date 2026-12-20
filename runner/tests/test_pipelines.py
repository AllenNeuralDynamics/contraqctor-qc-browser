import importlib.metadata

import pytest

from qc_runner import pipelines
from qc_runner.cli import main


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

    code = main(["run", "--pipeline", "nope"])

    assert code != 0
    err = capsys.readouterr().err
    assert "nope" in err
    assert "fake" in err


def test_cli_run_no_pipelines_installed_returns_2(fake_registry, capsys):
    fake_registry({})

    assert main(["run", "--pipeline", "nope"]) == 2

    assert "no pipelines" in capsys.readouterr().err.lower()


def test_cli_run_requires_pipeline(fake_registry):
    fake_registry({"fake": fake_run_qc})

    with pytest.raises(SystemExit) as exc:
        main(["run"])

    assert exc.value.code != 0
