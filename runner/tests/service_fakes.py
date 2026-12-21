"""Synthetic platforms, sessions, caches, subprocesses and channels for the service tests. No real data."""

import dataclasses
import datetime
import threading
from pathlib import Path

from contraqctor.qc.results import ResultsFile, append_to_cache

from qc_runner.discover import SessionRow
from qc_runner.platforms import Platform, load_platforms
from qc_runner.service.notify import Message, Notifier
from qc_runner.service.pins import Pins
from qc_runner.service.stats import CachedSession, Snapshot

EXAMPLE_REGISTRY = Path(__file__).resolve().parents[1] / "examples" / "platforms.vr-foraging.yaml"

UTC = datetime.UTC
MOUNT = "s3://aind-open-data/"
PINS = Pins(
    pipeline_package="aind-behavior-vr-foraging",
    pipeline_version="1.4.2",
    pipeline_commit="0894ea4",
    contraqctor_version="0.6.1",
    contraqctor_commit="bef36c5",
    contract_name="VrForagingDataset",
    contract_version="1.0.0",
    runner_commit="abc1234",
)


def day(number: int, hour: int = 10) -> datetime.datetime:
    return datetime.datetime(2026, 1, 1, hour, tzinfo=UTC) + datetime.timedelta(days=number)


def platform(tmp_path: Path, **changes) -> Platform:
    """The packaged VR Foraging platform, with a local output folder."""
    base = load_platforms(EXAMPLE_REGISTRY)["vr-foraging"]
    defaults = {
        "output": str(tmp_path / "out"),
        "session_table": str(tmp_path / "session.parquet"),
        "mounts": {MOUNT: str(tmp_path / "raw")},
    }
    return dataclasses.replace(base, **{**defaults, **changes})


def row(session_id: str, version: str | None, when: datetime.datetime | None, bucket: str = MOUNT) -> SessionRow:
    return SessionRow(session_id, f"{bucket}{session_id}", session_id, "1.3.2", when, version)


def cached(session_id: str, contraqctor: str = "0.6.1", created: datetime.datetime | None = None, **extra):
    return CachedSession(session_id, created or day(30), contraqctor, "1.0.0", **extra)


def snapshot(rows, cache=(), loaded: datetime.datetime | None = None, runner_errors=None) -> Snapshot:
    return Snapshot(
        list(rows),
        {item.session_id: item for item in cache},
        loaded or datetime.datetime.now(UTC),
        runner_errors=dict(runner_errors or {}),
    )


def results_file(created: datetime.datetime, contraqctor: str, rig: str | None = None, failed: int = 0) -> ResultsFile:
    return ResultsFile.model_validate(
        {
            "created": created,
            "contraqctor_version": contraqctor,
            "contract": {"name": "VrForagingDataset", "version": "1.0.0"},
            "session": None,
            "rig": {"rig_name": rig} if rig else None,
            "summary": {"passed": 1, "failed": failed},
            "results": [
                {
                    "group": None,
                    "suite": "pkg.Qc",
                    "test": "test_a",
                    "stream": None,
                    "status": "failed" if failed else "passed",
                    "message": None,
                    "description": None,
                }
            ],
        }
    )


def write_cache(cache: Path, entries: list[tuple[str, datetime.datetime, str]]) -> Path:
    """Appends ``(session_id, created, contraqctor_version)`` entries to a cache, one part per call."""
    append_to_cache(
        cache,
        [(results_file(created, version), sid, f"a_{sid}", f"a_{sid}") for sid, created, version in entries],
    )
    return cache


class FakeProcess:
    """A finished (or, with ``gate``, a blocked) ``qc-runner run``."""

    pid = 4242

    def __init__(self, lines: list[str], code: int, gate: threading.Event | None = None, fail_after: int | None = None):
        self._lines = lines
        self._code = code
        self._gate = gate
        self._fail_after = fail_after
        self.killed = False
        self.stdout = self._read()

    def _read(self):
        if self._gate is not None:
            self._gate.wait(10)
        for index, line in enumerate(self._lines):
            if index == self._fail_after:
                raise OSError("the pipe broke")
            yield line

    def poll(self):
        return -9 if self.killed else None

    def kill(self) -> None:
        self.killed = True

    def terminate(self) -> None:
        self.killed = True

    def wait(self, timeout: float | None = None) -> int:
        return -9 if self.killed else self._code


class FakePopen:
    """Records the command lines it is given, and returns a :class:`FakeProcess`."""

    def __init__(
        self, lines: list[str] = (), code: int = 0, gate: threading.Event | None = None, fail_after: int | None = None
    ):
        self.lines = list(lines)
        self.code = code
        self.gate = gate
        self.fail_after = fail_after
        self.calls: list[tuple[list[str], dict]] = []
        self.processes: list[FakeProcess] = []

    def __call__(self, command, **kwargs):
        self.calls.append((list(command), kwargs))
        self.processes.append(FakeProcess(self.lines, self.code, self.gate, self.fail_after))
        return self.processes[-1]


class FakeNotifier(Notifier):
    kind = "teams"

    def __init__(self, configured: bool = True):
        self._configured = configured
        self.sent: list[Message] = []

    @property
    def configured(self) -> bool:
        return self._configured

    @property
    def missing(self) -> str:
        return "set TEST_WEBHOOK"

    def send(self, message: Message) -> None:
        self.sent.append(message)


def cli_output(*lines: str) -> list[str]:
    """Lines as ``qc-runner run`` logs them."""
    return [f"2026-01-02 02:00:0{index % 10},000 INFO qc_runner.cli: {line}\n" for index, line in enumerate(lines)]


def assert_lock_released(cache) -> None:
    """The run lock is never deleted: it is a file marked ``released``, which no live pass holds."""
    import json

    from qc_runner.lock import LOCK_FILE

    content = json.loads((Path(cache) / LOCK_FILE).read_text())
    assert content.get("released"), content
