"""Publish FIP QC for the longest recording of each session."""

import csv
import json
import logging
import shutil
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath

from aind_physiology_fip.data_contract import versions
from aind_physiology_fip.data_qc import DataQcCli
from contraqctor.qc.results import RESULTS_FILE, RESULTS_FOLDER, read_results

from qc_runner.pipelines import IMPORTED_RESULTS, InputNotReady
from qc_runner.platforms import Platform

logger = logging.getLogger(__name__)


def platform() -> Platform:
    code = "aind-physiology-fip"
    return Platform(
        id="AindPhysioFip",
        name="AindPhysioFip",
        pipeline="fip",
        query="qc_runner.discover:query_metadata_db",
        query_filter={"data_description.data_level": "raw", "acquisition.data_streams.code.name": code},
        version_code_name=code,
        version_inference="qc_fip:infer_version",
        contract="aind_physiology_fip.data_contract:FipDataset",
        package="aind-physiology-fip",
        mounts={"s3://aind-open-data/": "/mnt/aind-open-data"},
        output="/tmp/fip-qc",
    )


def _event_time(path: Path) -> str:
    with path.open(encoding="utf-8") as lines:
        entry = None
        for line in lines:
            if line.strip():
                entry = line
    if entry is None:
        raise ValueError(f"No events in {path}")
    return json.loads(entry)["data"]


def _camera_times(path: Path) -> tuple[str, str]:
    with path.open(encoding="utf-8", newline="") as stream:
        rows = csv.DictReader(stream)
        first = next(rows, None)
        if first is None:
            raise ValueError(f"No camera metadata in {path}")
        last = first
        for row in rows:
            last = row
    return first["CpuTime"], last["CpuTime"]


def _elapsed(start: str, end: str) -> timedelta:
    seconds = datetime.fromisoformat(end) - datetime.fromisoformat(start)
    if seconds <= timedelta(0):
        raise ValueError("Recording duration must be positive")
    return seconds


def _duration(recording: Path) -> timedelta:
    events = recording / "SoftwareEvents"
    try:
        return _elapsed(_event_time(events / "StartSessionTime.json"), _event_time(events / "EndSessionTime.json"))
    except (OSError, ValueError, KeyError, TypeError):
        pass
    for camera in ("camera_green_iso_metadata.csv", "camera_red_metadata.csv"):
        try:
            return _elapsed(*_camera_times(recording / camera))
        except (OSError, ValueError, KeyError, TypeError, csv.Error):
            continue
    raise InputNotReady(f"No usable FIP timestamps in {recording.name}")


def _longest(session: Path) -> tuple[Path, timedelta]:
    recordings = sorted(path for path in (session / "fib").glob("fip_*") if path.is_dir())
    if not recordings:
        raise InputNotReady("No FIP recordings are available under fib/")
    return max(((path, _duration(path)) for path in recordings), key=lambda item: item[1])


def infer_version(session: Path) -> str | None:
    recording, _ = _longest(session)
    return versions.infer_version(recording)


def _import_results(source: Path, output: Path) -> None:
    try:
        results = read_results(source)
        artifacts = set()
        for result in results.results:
            for artifact in result.artifacts:
                path = PurePosixPath(artifact.path)
                if path.is_absolute() or ".." in path.parts or "\\" in artifact.path or ":" in artifact.path:
                    raise ValueError(f"Invalid artifact path: {artifact.path}")
                if not (source / path).resolve().is_relative_to(source.resolve()):
                    raise ValueError(f"Artifact outside the results folder: {artifact.path}")
                artifacts.add(path)
        output.mkdir(parents=True, exist_ok=True)
        for path in sorted(artifacts):
            target = output / path
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / path, target)
        shutil.copyfile(source / RESULTS_FILE, output / RESULTS_FILE)
    except (OSError, ValueError) as error:
        raise InputNotReady(f"The rig QC bundle is unavailable or incomplete: {error}") from error


def run_qc(session: Path, output: Path) -> object | None:
    recording, duration = _longest(session)
    source = session / "fib" / RESULTS_FOLDER / recording.name
    imported = (source / RESULTS_FILE).is_file()
    logger.info("Selected FIP recording %s (%.3f seconds)", recording.name, duration.total_seconds())
    if imported:
        _import_results(source, output)
    else:
        DataQcCli(data_path=recording, output_path=output).cli_cmd()
    provenance = {"recording": recording.name, "duration_seconds": duration.total_seconds(), "imported": imported}
    (output / "fip-recording.json").write_text(json.dumps(provenance, indent=2) + "\n", encoding="utf-8")
    return IMPORTED_RESULTS if imported else None
