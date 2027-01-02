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


def session(folder, name, file, data, project="Photometry | pilot"):
    (folder / name).mkdir()
    (folder / name / file).write_text(json.dumps(data))
    (folder / name / "data_description.json").write_text(json.dumps({"project_name": project}))


def test_a_run_shows_its_session_and_metadata(run, tmp_path):
    acquisition = {
        "subject_id": "876404",
        "instrument_id": "FRG.2-D",
        "acquisition_type": "AindDynamicForaging",
        "acquisition_start_time": "2026-12-18T20:26:49.938998Z",
        "acquisition_end_time": "2026-12-18T21:58:22Z",
        "experimenters": ["ada.l"],
    }
    session(tmp_path, DONE, "acquisition.json", acquisition)
    lines = [f"{LOG}started {DONE}", f"{LOG}{DONE} warning passed=38 failed=0 warning=2"]
    flow_run, (table,) = run(lines, dry_run=False)
    assert flow_run.name == f"AindPhysioFip · ingest · {DONE}"
    assert {"subject:876404", "rig:FRG.2-D"} <= set(flow_run.tags)
    link = f"[{DONE}](https://viewer/?root=https%3A%2F%2Fbucket.s3.amazonaws.com%2Fqc%2Ffip%2F&session={DONE})"
    expected = f"| {link} | warning | 876404 | FRG.2-D | AindDynamicForaging | 2026-12-18 20:26 | 92 | ada.l | "
    assert expected + "Photometry / pilot |" in table


def test_a_failed_run_still_shows_its_sessions(run):
    lines = [
        f"{LOG}started {DONE}",
        f"{LOG}started {BAD}",
        f"{LOG}{DONE} failed passed=1",
        f"{LOG}{BAD} runner-error: no",
    ]
    flow_run, (table,) = run(lines, code=1, dry_run=False)
    assert flow_run.state.is_failed()
    assert flow_run.name == f"AindPhysioFip · ingest · {DONE} +1"
    assert f"| {BAD} | runner-error |" in table


def test_a_preview_lists_sessions_and_an_empty_pass_says_so(run):
    flow_run, (table,) = run(["26 sessions pending; listing 1.", f"{DONE}\t2026-12-18\t{DONE}\t/mnt/{DONE}"])
    assert flow_run.name == f"AindPhysioFip · preview · {DONE}"
    assert f"| {DONE} | pending |" in table
    flow_run, artifacts = run([f"{LOG}0 sessions pending (26 in the table, 26 already processed); processing 0."])
    assert flow_run.name == "AindPhysioFip · preview · no sessions"
    assert artifacts == []


def test_metadata_of_older_and_unreadable_sessions(tmp_path):
    old = {"subject_id": "1", "rig_id": "4A", "session_type": "VR", "experimenter_full_name": ["Ada L"]}
    session(tmp_path, "old", "session.json", old)
    assert flow.session_metadata(tmp_path / "old") == {
        "Subject": "1",
        "Rig": "4A",
        "Type": "VR",
        "Experimenters": "Ada L",
        "Project": "Photometry | pilot",
    }
    assert flow.session_metadata(tmp_path / "missing") == {}
