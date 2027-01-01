"""The image's entrypoint, without Docker: it is sourced by bash with mount-s3, setpriv, id, stat and chown stubbed, and
checked to mount as root with --allow-other and to run the command as the unprivileged service user."""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ENTRYPOINT = Path(__file__).resolve().parents[1] / "pipelines" / "vr-foraging" / "docker-entrypoint.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(
    BASH is None or (sys.platform == "win32" and "system32" in BASH.lower()),
    reason="needs bash (on Windows, Git's, not WSL's)",
)

STUBS = {
    # `id -u`: root unless STUB_UID says otherwise.
    "id": 'echo "${STUB_UID:-0}"',
    "mountpoint": '[[ -e "$STUB_DIR/mounted" ]]',
    "mount-s3": (
        'if [[ $1 == --help ]]; then echo "  --memory-target <MiB>"; exit 0; fi\n'
        'echo "$*" >>"$STUB_DIR/mount-s3.calls"; touch "$STUB_DIR/mounted"'
    ),
    # Records its options and runs the command after `--`, as the real one does once it has switched user.
    "setpriv": (
        'echo "$*" >>"$STUB_DIR/setpriv.calls"\nwhile [[ $# -gt 0 && $1 != -- ]]; do shift; done; shift; exec "$@"'
    ),
    # `stat -c %u <dir>` gives STUB_OWNER (root by default); `stat -- <mount>` fails with STUB_STAT_EXIT.
    "stat": 'if [[ $1 == -c ]]; then echo "${STUB_OWNER:-0}"; else exit "${STUB_STAT_EXIT:-0}"; fi',
    "chown": 'echo "$*" >>"$STUB_DIR/chown.calls"',
    # `find <dir> ! -user 10001 -print -quit` gives STUB_FOREIGN (an entry not owned by the service user), if set.
    "find": '[[ -n "${STUB_FOREIGN:-}" ]] && echo "$STUB_FOREIGN"; exit 0',
    "qc-runner-service": 'echo "service: $* HOME=$HOME USER=$USER"',
    "qc-runner": 'echo "cli: $* HOME=$HOME USER=$USER"',
}


class Entrypoint:
    def __init__(self, tmp_path: Path):
        self.dir = tmp_path
        self.bin = tmp_path / "bin"
        self.bin.mkdir()
        for name, body in STUBS.items():
            stub = self.bin / name
            stub.write_text(f"#!/bin/bash\n{body}\n", newline="\n")
            stub.chmod(0o755)
        self.data = tmp_path / "data"
        self.data.mkdir()

    def path(self, path: Path) -> str:
        return path.as_posix()

    def run(self, *args: str, **stubs: str) -> subprocess.CompletedProcess:
        script = 'source "$ENTRYPOINT"\nMOUNT_POINT="$STUB_DIR/mnt"\nmain "$@"\n'
        env = {
            **os.environ,
            "ENTRYPOINT": self.path(ENTRYPOINT),
            "STUB_DIR": self.path(self.dir),
            # Set here, not in the script: Git's bash converts a Windows PATH, but not a C:/ path added to it.
            "PATH": f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            **stubs,
        }
        env.pop("QC_RUNNER_SERVICE_DATA", None)
        return subprocess.run(
            [BASH, "-c", script, "entrypoint", *args], env=env, capture_output=True, text=True, timeout=60
        )

    def calls(self, name: str) -> list[str]:
        path = self.dir / f"{name}.calls"
        return path.read_text().splitlines() if path.exists() else []


@pytest.fixture
def entrypoint(tmp_path):
    return Entrypoint(tmp_path)


DROP = "--reuid=10001 --regid=10001 --init-groups --inh-caps=-all --bounding-set=-all --no-new-privs --"


def test_serve_mounts_as_root_then_runs_the_service_as_qcrunner(entrypoint):
    data = entrypoint.path(entrypoint.data)
    result = entrypoint.run("serve", "--host", "0.0.0.0", "--data-dir", data)
    assert result.returncode == 0, result.stderr
    [mount] = entrypoint.calls("mount-s3")
    assert mount.startswith("--read-only --no-sign-request --allow-other --memory-target 512 aind-open-data ")
    # The readiness check reads the mount as the service user, then the service is exec'd as that user.
    readiness, service = entrypoint.calls("setpriv")
    assert readiness.startswith(DROP) and readiness.endswith(f"stat -- {entrypoint.path(entrypoint.dir)}/mnt")
    assert service == f"{DROP} env HOME=/home/qcrunner USER=qcrunner LOGNAME=qcrunner qc-runner-service " + (
        f"--host 0.0.0.0 --data-dir {data}"
    )
    assert result.stdout.strip() == f"service: --host 0.0.0.0 --data-dir {data} HOME=/home/qcrunner USER=qcrunner"
    # The data folder was root's (an existing volume): it is handed to the service user.
    assert entrypoint.calls("chown") == [f"-R 10001:10001 -- {data}"]


@pytest.mark.parametrize(("foreign", "chowned"), [("", False), ("/data/logs/run-1.log", True)])
def test_a_data_folder_of_qcrunner_is_handed_over_again_when_anything_in_it_is_not(entrypoint, foreign, chowned):
    data = entrypoint.path(entrypoint.data)
    result = entrypoint.run("serve", "--data-dir", data, STUB_OWNER="10001", STUB_FOREIGN=foreign)
    assert result.returncode == 0, result.stderr
    assert entrypoint.calls("chown") == ([f"-R 10001:10001 -- {data}"] if chowned else [])


def test_a_data_folder_owned_by_another_user_is_left_alone(entrypoint):
    data = entrypoint.path(entrypoint.data)
    result = entrypoint.run("serve", f"--data-dir={data}", STUB_OWNER="1000")
    assert result.returncode == 0, result.stderr
    assert entrypoint.calls("chown") == []
    assert result.stdout.startswith("service: ")


def test_an_unreadable_mount_stops_before_the_service_starts(entrypoint):
    result = entrypoint.run("serve", "--data-dir", entrypoint.path(entrypoint.data), STUB_STAT_EXIT="1")
    assert result.returncode == 1
    assert "cannot read it" in result.stderr and "--allow-other" in result.stderr
    assert "service:" not in result.stdout


def test_run_fills_in_the_mount_and_drops_to_qcrunner(entrypoint):
    result = entrypoint.run("run", "--dry-run")
    assert result.returncode == 0, result.stderr
    mount = f"{entrypoint.path(entrypoint.dir)}/mnt"
    # No --pipeline or --output: qc-runner takes them from the registry's platform with QC_RUNNER_OUTPUT applied, as
    # the service does, so a bare run never writes to the registry's output when the environment says otherwise.
    assert result.stdout.strip() == (
        f"cli: run --dry-run --mount s3://aind-open-data/={mount} HOME=/home/qcrunner USER=qcrunner"
    )
    assert len(entrypoint.calls("mount-s3")) == 1
    assert entrypoint.calls("setpriv")[-1].startswith(DROP)


def test_help_and_other_subcommands_mount_nothing_and_still_drop(entrypoint):
    for args in (["serve", "--help"], ["run", "-h"], ["pipelines"]):
        result = entrypoint.run(*args)
        assert result.returncode == 0, result.stderr
        assert "HOME=/home/qcrunner" in result.stdout
    assert entrypoint.calls("mount-s3") == [] and entrypoint.calls("chown") == []
    assert len(entrypoint.calls("setpriv")) == 3


def test_a_container_started_as_another_user_runs_the_command_as_it(entrypoint):
    result = entrypoint.run("pipelines", STUB_UID="1000", HOME="/somewhere")
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().startswith("cli: pipelines HOME=/somewhere")
    assert entrypoint.calls("setpriv") == []
