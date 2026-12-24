"""The runner-side adapters registered in the ``contraqctor.qc_pipelines`` group."""

from contraqctor.qc.results import read_results

from qc_runner.adapters import vr_foraging
from qc_runner.pipelines import find_pipelines


def test_vr_foraging_is_registered():
    loaded, broken = find_pipelines()
    assert loaded.get("vr_foraging") is vr_foraging.run_qc
    assert "vr_foraging" not in broken


def test_vr_foraging_writes_an_error_result_when_the_session_cannot_be_opened(tmp_path):
    session = tmp_path / "not-a-session"
    session.mkdir()
    output = tmp_path / "out"
    vr_foraging.run_qc(session, output)
    results = read_results(output)
    assert results.summary.error == 1
    (result,) = results.results
    assert (result.group, result.test, result.status) == ("pipeline", "run_qc", "error")
