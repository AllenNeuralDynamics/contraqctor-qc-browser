# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "contraqctor[cache] @ git+https://github.com/AllenNeuralDynamics/contraqctor@c798a60dad8251cbadf059f90f641df64b08909b",
# ]
# ///
"""Writes the synthetic QC fixtures used by the browser tests.

Three sessions on two rigs, made from contraqctor's example results folder
(tests/test_qc/fixtures/contraqctor_qc_example at the pinned commit), each written to
``results/<asset>/contraqctor_qc/``, then one cache built from the three into ``results/cache/``,
so ``results/`` is a data root laid out as the browser reads it.

``many/cache/`` is a second data root, a cache only (no results folders): 42 sessions on 36 rigs, so
the filters are tried at scale. Its first part was written without the ``experimenter`` column, as
contraqctor wrote parts before the column was added, so the browser must read a cache where only
some parts have it. ``legacy/cache/`` (not written here) is a cache whose parts all predate the column.

Everything here is made up: subjects, rigs, experimenters and dates. Never copy real session
results into this folder; the repository is public and session metadata can hold names.

Run from anywhere:

    uv run tests/fixtures/make-fixtures.py

or, with an explicit environment:

    uv run --with "contraqctor[cache] @ git+https://github.com/AllenNeuralDynamics/contraqctor@c798a60dad8251cbadf059f90f641df64b08909b" python tests/fixtures/make-fixtures.py

Pass ``--example <folder>`` to start from a local copy of the example folder instead of
downloading it.
"""

import argparse
import copy
import json
import shutil
import urllib.request
from pathlib import Path

import pyarrow.parquet as pq
from contraqctor.qc.results import ResultsFile, append_to_cache, build_cache, read_manifest, read_results

COMMIT = "c798a60dad8251cbadf059f90f641df64b08909b"
EXAMPLE_URL = (
    f"https://raw.githubusercontent.com/AllenNeuralDynamics/contraqctor/{COMMIT}/tests/test_qc/fixtures/contraqctor_qc_example/"
)
PLOT = "assets/Behavior.test_event_plot.asset.png"

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
CACHE = RESULTS / "cache"
MANY = HERE / "many" / "cache"
EXPERIMENTERS = [["Ada Example"], ["Bo Sample"], ["Cy Placeholder"], ["Ada Example", "Bo Sample"]]

# key -> (status, message) changes, per session; "drop" leaves the result out of the session
CAMERA = "CameraQc.test_frame_rate @ cameras[*]"
SESSIONS = [
    {
        "asset": "rig-a_100001_2026-01-05",
        "rig": "rig-a",
        "computer": "RIG-A-PC",
        "subject": "100001",
        "date": "2026-01-05T09:30:00Z",
        "created": "2026-01-05T11:00:00.000000Z",
        "version": "1.0.0",
        "experimenter": ["Ada Example"],
        "changes": {},
    },
    {
        "asset": "rig-a_100002_2026-01-06",
        "rig": "rig-a",
        "computer": "RIG-A-PC",
        "subject": "100002",
        "date": "2026-01-06T10:15:00Z",
        "created": "2026-01-06T12:00:00.000000Z",
        "version": "1.0.0",
        "experimenter": "Bo Sample",
        "changes": {
            "EventsQc.test_parse_events @ events": ("passed", "Events parsed."),
            "EventsQc.test_register_errors @ events": ("passed", "Every request got a response."),
            (CAMERA, "SideCamera"): ("failed", "Frame rate is 52.1 Hz, below 59 Hz."),
        },
    },
    {
        "asset": "rig-b_100001_2026-01-07",
        "rig": "rig-b",
        "computer": "RIG-B-PC",
        "subject": "100001",
        "date": "2026-01-07T14:45:00Z",
        "created": "2026-01-07T16:00:00.000000Z",
        "version": "1.1.0",
        "experimenter": ["Ada Example", "Cy Placeholder"],
        "changes": {
            "EventsQc.test_clock_drift @ events": ("passed", "Clock drift is nominal."),
            "EventsQc.test_video_sync @ events": "drop",
            "SessionQc.test_session_duration @ Session": ("failed", "Session lasted 412 s, below 1800 s."),
        },
    },
]


def fetch(example: Path | None, relative: str) -> bytes:
    if example is not None:
        return (example / relative).read_bytes()
    with urllib.request.urlopen(EXAMPLE_URL + relative) as response:
        return response.read()


def change_key(entry: dict) -> object:
    instance = (entry.get("stream") or {}).get("instance") or []
    return (entry["key"], "/".join(instance)) if instance else entry["key"]


def make_session(template: dict, spec: dict) -> dict:
    results = copy.deepcopy(template)
    results["created"] = spec["created"]
    results["contract"]["version"] = spec["version"]
    session = results["session"]
    session["date"] = spec["date"]
    session["subject"] = spec["subject"]
    session["session_name"] = f"{spec['subject']}_{spec['date'].replace(':', '').replace('-', '')}"
    session["experimenter"] = spec["experimenter"]
    results["rig"]["rig_name"] = spec["rig"]
    results["rig"]["computer_name"] = spec["computer"]

    kept = []
    for entry in results["results"]:
        change = spec["changes"].get(change_key(entry))
        if change == "drop":
            continue
        if change is not None:
            entry["status"], entry["message"] = change
            if entry["status"] != "error":
                entry["error"] = None
        kept.append(entry)
    results["results"] = kept

    summary = {status: 0 for status in ("passed", "failed", "warning", "skipped", "error")}
    for entry in kept:
        summary[entry["status"]] += 1
    results["summary"] = summary
    return results


def many_sessions(template: dict) -> list[tuple[ResultsFile, str, str, str]]:
    """42 sessions on 36 rigs (rig-01 to rig-36), the last without any session or rig metadata."""
    entries = []
    for i in range(42):
        day = 1 + i % 28
        month = 2 + i // 28
        spec = {
            "asset": f"rig-{i % 36 + 1:02d}_{200001 + i % 12}_2026-{month:02d}-{day:02d}",
            "rig": f"rig-{i % 36 + 1:02d}",
            "computer": f"PC-{i % 36 + 1:02d}",
            "subject": str(200001 + i % 12),
            "date": f"2026-{month:02d}-{day:02d}T10:00:00Z",
            "created": f"2026-{month:02d}-{day:02d}T12:00:00.000000Z",
            "version": "1.0.0",
            "experimenter": EXPERIMENTERS[i % len(EXPERIMENTERS)],
            "changes": {},
        }
        results = make_session(template, spec)
        if i == 41:
            spec["asset"] = "unlabelled-session"
            results["session"] = None
            results["rig"] = None
        entries.append((ResultsFile.model_validate(results), spec["asset"], spec["asset"], f"{spec['asset']}/contraqctor_qc"))
    return entries


def make_many(template: dict) -> None:
    shutil.rmtree(MANY, ignore_errors=True)
    entries = many_sessions(template)
    append_to_cache(MANY, entries[:12])
    # the first part as contraqctor wrote it before the experimenter column existed
    old = MANY / read_manifest(MANY)["tables"]["sessions"][0]
    pq.write_table(pq.read_table(old).drop_columns(["experimenter"]), old)
    append_to_cache(MANY, entries[12:])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--example", type=Path, help="a local copy of contraqctor's example contraqctor_qc folder")
    args = parser.parse_args()

    template = json.loads(fetch(args.example, "results.json"))
    plot = fetch(args.example, PLOT)

    shutil.rmtree(CACHE, ignore_errors=True)
    folders = []
    for spec in SESSIONS:
        folder = RESULTS / spec["asset"] / "contraqctor_qc"
        shutil.rmtree(folder.parent, ignore_errors=True)
        (folder / "assets").mkdir(parents=True)
        results = make_session(template, spec)
        (folder / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
        (folder / PLOT).write_bytes(plot)
        read_results(folder)  # the file must still be valid
        folders.append(folder)

    build_cache(folders, CACHE)
    print(f"wrote {len(folders)} sessions to {RESULTS} and their cache to {CACHE}")
    make_many(template)
    print(f"wrote the 42-session cache to {MANY}")


if __name__ == "__main__":
    main()
