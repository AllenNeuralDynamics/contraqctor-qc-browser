import json
import subprocess
import sys

import flow
import pytest
from prefect import get_client
from prefect.client.schemas.filters import ArtifactFilter
from prefect.testing.utilities import prefect_test_harness

DONE, BAD = "876404_2026-12-18_20-26-49", "876405_2026-12-19_20-26-49"
LOG = "2027-01-02 06:16:00,504 INFO qc_runner.cli: "


@pytest.fixture(scope="module", autouse=True)
def server():
    with prefect_test_harness():
        yield


@pytest.fixture
def run(tmp_path, monkeypatch):
    """Runs the FIP flow with the container replaced by a process that prints ``lines``."""
    monkeypatch.setenv("QC_RUNNER_VIEWER_URL", "https://viewer/")
    monkeypatch.delenv("AWS_CONFIG_FILE", raising=False)
    popen = subprocess.Popen

    def call(lines, code=0, **parameters):
        script = f"import sys; print({chr(10).join(lines)!r}); sys.exit({code})"
        monkeypatch.setattr(
            flow.subprocess, "Popen", lambda _, **kwargs: popen([sys.executable, "-c", script], **kwargs)
        )
        state = flow.physio_fip(
            platform="AindPhysioFip",
            image="image",
            raw_data_mount=str(tmp_path),
            output="s3://bucket/qc/fip",
            return_state=True,
            **parameters,
        )
        with get_client(sync_client=True) as client:
            flow_run = client.read_flow_run(state.state_details.flow_run_id)
            artifacts = client.read_artifacts(artifact_filter=ArtifactFilter(flow_run_id={"any_": [flow_run.id]}))
        return flow_run, [artifact.data for artifact in artifacts if artifact.type == "markdown"]

    return call


def session(folder, name, logs="behavior/Logs", kind="output", **model):
    (folder / name / logs).mkdir(parents=True, exist_ok=True)
    (folder / name / logs / f"session_{kind}.json").write_text(json.dumps(model))
    (folder / name / logs / f"rig_{kind}.json").write_text(json.dumps({"rig_name": "FRG.2-D"}))


def test_a_run_shows_its_session_and_metadata(run, tmp_path):
    people = ["ada.l", "grace|h"]
    session(tmp_path, DONE, subject="876404", date="2026-12-18T20:26:49.938998Z", experimenter=people)
    lines = [f"{LOG}started {DONE}", f"{LOG}{DONE} warning passed=38 failed=0 warning=2"]
    flow_run, (table,) = run(lines, dry_run=False)
    assert flow_run.name == DONE
    assert {"subject:876404", "rig:FRG.2-D"} <= set(flow_run.tags)
    link = f"[{DONE}](https://viewer/?root=https%3A%2F%2Fbucket.s3.amazonaws.com%2Fqc%2Ffip%2F&session={DONE})"
    assert f"| {link} | warning | 876404 | FRG.2-D | 2026-12-18 20:26 | ada.l, grace/h |" in table


def test_a_failed_run_still_shows_its_sessions(run):
    lines = [
        f"{LOG}started {DONE}",
        f"{LOG}started {BAD}",
        f"{LOG}{DONE} failed passed=1",
        f"{LOG}{BAD} runner-error: no",
    ]
    flow_run, (table,) = run(lines, code=1, dry_run=False)
    assert flow_run.state.is_failed()
    assert flow_run.name == f"{DONE} +1"
    assert f"| {BAD} | runner-error |" in table


def test_a_preview_lists_sessions_and_an_empty_pass_says_so(run):
    flow_run, (table,) = run(["26 sessions pending; listing 1.", f"{DONE}\t2026-12-18\t{DONE}\t/mnt/{DONE}"])
    assert flow_run.name == f"preview · {DONE}"
    assert f"| {DONE} | pending |" in table
    flow_run, artifacts = run([f"{LOG}0 sessions pending (26 in the table, 26 already processed); processing 0."])
    assert flow_run.name == "preview · no sessions"
    assert artifacts == []
    flow_run, _ = run([], dry_run=False)
    assert flow_run.name == "no sessions"
    flow_run, _ = run([f"{LOG}started {DONE}"], dry_run=False, retry_session_ids=[DONE])
    assert flow_run.name == f"retry · {DONE}"


def test_metadata_prefers_the_output_models_and_falls_back(tmp_path):
    session(tmp_path, "both", kind="input", subject="input")
    session(tmp_path, "both", kind="output", subject="output")
    session(tmp_path, "input", kind="input", subject="1", experimenter=None)
    session(tmp_path, "fip", logs="fib/fip_2026-12-18T123222/Logs", subject="2")
    (tmp_path / "broken/behavior/Logs").mkdir(parents=True)
    (tmp_path / "broken/behavior/Logs/session_input.json").write_text("{")
    assert flow.session_metadata(tmp_path / "both")["Subject"] == "output"
    assert flow.session_metadata(tmp_path / "input") == {"Subject": "1", "Rig": "FRG.2-D"}
    assert flow.session_metadata(tmp_path / "fip")["Subject"] == "2"
    assert flow.session_metadata(tmp_path / "broken") == flow.session_metadata(tmp_path / "missing") == {}
