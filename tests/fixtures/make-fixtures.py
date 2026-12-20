# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "contraqctor[cache] @ git+https://github.com/AllenNeuralDynamics/contraqctor@c798a60dad8251cbadf059f90f641df64b08909b",
# ]
# ///
"""Writes the synthetic QC fixtures used by the browser tests.

Three sessions on two rigs, made from contraqctor's example results folder
(tests/test_qc/fixtures/contraqctor_qc_example at the pinned commit), each written to
``results/<asset>/`` (``results.json`` and ``assets/``), then one cache built from the three into
``results/cache/`` with ``location`` set to the asset name, so ``results/`` is a data root laid out as the
browser reads it. Every cache here uses that flat layout; the browser also reads the older
``<asset>/contraqctor_qc`` locations, which the unit tests cover.

``many/cache/`` is a second data root, a cache only (no results folders): 42 sessions on 36 rigs, so
the filters are tried at scale. Its first part was written without the ``experimenter`` column, as
contraqctor wrote parts before the column was added, so the browser must read a cache where only
some parts have it. ``legacy/cache/`` (not written here) is a cache whose parts all predate the column.

``insights/cache/`` is a third data root, a cache only, for the cross-session views: 210 sessions over ten weeks
(2026-09-07 to 2026-11-15) on 34 rigs, two contract versions (1.0.0, then 2.0.0 from 2026-10-12) and two contraqctor
versions, with event checks that fail together (more often under 2.0.0), two rigs whose side camera drops frames in
the last weeks, metric values around their expected ranges, and some sessions of an unknown subject.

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
import datetime as dt
import json
import random
import shutil
import urllib.request
from pathlib import Path

import pyarrow.parquet as pq
from contraqctor.qc.results import ResultsFile, append_to_cache, read_manifest, read_results

COMMIT = "c798a60dad8251cbadf059f90f641df64b08909b"
EXAMPLE_URL = (
    f"https://raw.githubusercontent.com/AllenNeuralDynamics/contraqctor/{COMMIT}/tests/test_qc/fixtures/contraqctor_qc_example/"
)
PLOT = "assets/Behavior.test_event_plot.asset.png"

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
CACHE = RESULTS / "cache"
MANY = HERE / "many" / "cache"
INSIGHTS = HERE / "insights" / "cache"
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
        entries.append((ResultsFile.model_validate(results), spec["asset"], spec["asset"], spec["asset"]))
    return entries


def make_many(template: dict) -> None:
    shutil.rmtree(MANY, ignore_errors=True)
    entries = many_sessions(template)
    append_to_cache(MANY, entries[:12])
    # the first part as contraqctor wrote it before the experimenter column existed
    old = MANY / read_manifest(MANY)["tables"]["sessions"][0]
    pq.write_table(pq.read_table(old).drop_columns(["experimenter"]), old)
    append_to_cache(MANY, entries[12:])


def insight_session(template: dict, i: int, day: dt.date, rng: random.Random) -> tuple[ResultsFile, str]:
    """One session of the insights cache: statuses and metric values drawn from ``rng``, made up throughout."""
    rig = f"rig-{(i * 7) % 34 + 1:02d}"
    v2 = day >= dt.date(2026, 10, 12)
    subject = None if i % 25 == 24 else str(300001 + (i * 5) % 24)
    stamp = f"{day.isoformat()}T{9 + i % 3 * 3:02d}:00:00Z"
    asset = f"{rig}_{subject or 'nosubject'}_{day.isoformat()}_{i:03d}"
    spec = {
        "asset": asset,
        "rig": rig,
        "computer": f"PC-{rig[4:]}",
        "subject": subject or "000000",
        "date": stamp,
        "created": f"{day.isoformat()}T{10 + i % 3 * 3:02d}:00:00.000000Z",
        "version": "2.0.0" if v2 else "1.0.0",
        "experimenter": EXPERIMENTERS[i % len(EXPERIMENTERS)],
        "changes": {},
    }
    results = make_session(template, spec)
    results["contraqctor_version"] = "0.6.1" if day >= dt.date(2026, 9, 28) else "0.6.0"
    if subject is None:
        results["session"]["subject"] = None

    events_broken = rng.random() < (0.35 if v2 else 0.12)
    register_alone = rng.random() < 0.05
    camera_bad = rig in ("rig-03", "rig-17") and day >= dt.date(2026, 10, 5)
    duration_short = rng.random() < 0.08
    low, high = (26.0, 34.0) if v2 else (25.0, 35.0)
    rate = round(rng.gauss(33.0 if rig == "rig-05" else 30.0, 2.2), 2)

    def put(entry: dict, status: str, message: str) -> None:
        entry["status"], entry["message"] = status, message
        if status != "error":
            entry["error"] = None

    for entry in results["results"]:
        test = entry["test"]
        instance = "/".join((entry.get("stream") or {}).get("instance") or [])
        if test == "test_parse_events":
            put(entry, "error" if events_broken else "passed",
                "Error during test execution: Unexpected event type 'foo'." if events_broken else "Events parsed.")
            if events_broken and entry.get("error") is None:
                entry["error"] = {"type": "ValueError", "message": "Unexpected event type 'foo'.", "traceback": None}
        elif test == "test_register_errors":
            bad = events_broken or register_alone
            put(entry, "failed" if bad else "passed", "Some requests got no response." if bad else "Every request got a response.")
        elif test == "test_clock_drift":
            drift = round(abs(rng.gauss(1.5, 1.5)), 2)
            entry["metrics"] = {"drift_ms": drift}
            put(entry, "warning" if drift > 3 else "passed", "Clock drift is higher than usual." if drift > 3 else "Clock drift is nominal.")
        elif test == "test_event_rate":
            entry["metrics"] = {"rate_hz": rate, "n_events": int(rate * 30)}
            entry["metric_specs"] = {"rate_hz": {"unit": "Hz", "min": low, "max": high}}
            inside = low <= rate <= high
            put(entry, "passed" if inside else "failed", "Event rate is nominal." if inside else f"Event rate is {rate} Hz, outside {low}-{high} Hz.")
        elif test == "test_frame_rate":
            fps = round(52.0 + rng.random(), 2) if camera_bad and instance == "SideCamera" else round(rng.gauss(60.0, 0.25), 2)
            entry["metrics"] = {"frame_rate_hz": fps}
            inside = 59.0 <= fps <= 61.0
            put(entry, "passed" if inside else "failed", "Frame rate is nominal." if inside else f"Frame rate is {fps} Hz, below 59 Hz.")
        elif test == "test_session_duration":
            duration = 412.0 if duration_short else round(rng.gauss(3600, 200))
            entry["metrics"] = {"duration_s": duration}
            put(entry, "failed" if duration_short else "passed",
                "Session lasted 412 s, below 1800 s." if duration_short else "Session duration is nominal.")

    summary = {status: 0 for status in ("passed", "failed", "warning", "skipped", "error")}
    for entry in results["results"]:
        summary[entry["status"]] += 1
    results["summary"] = summary
    return ResultsFile.model_validate(results), asset


def make_insights(template: dict) -> None:
    shutil.rmtree(INSIGHTS, ignore_errors=True)
    rng = random.Random(20261219)
    entries = []
    start = dt.date(2026, 9, 7)
    for d in range(70):
        for k in range(3):
            i = d * 3 + k
            results, asset = insight_session(template, i, start + dt.timedelta(days=d), rng)
            entries.append((results, asset, asset, asset))
    append_to_cache(INSIGHTS, entries[:105])
    append_to_cache(INSIGHTS, entries[105:])


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--example", type=Path, help="a local copy of contraqctor's example results folder")
    parser.add_argument("--only", choices=["insights"], help="write only this cache, leaving the others as they are")
    args = parser.parse_args()

    template = json.loads(fetch(args.example, "results.json"))
    if args.only == "insights":
        make_insights(template)
        print(f"wrote the 210-session insights cache to {INSIGHTS}")
        return
    plot = fetch(args.example, PLOT)

    shutil.rmtree(CACHE, ignore_errors=True)
    entries = []
    for spec in SESSIONS:
        asset = spec["asset"]
        folder = RESULTS / asset
        shutil.rmtree(folder, ignore_errors=True)
        (folder / "assets").mkdir(parents=True)
        results = make_session(template, spec)
        (folder / "results.json").write_text(json.dumps(results, indent=2) + "\n", encoding="utf-8", newline="\n")
        (folder / PLOT).write_bytes(plot)
        # read back, so the file must still be valid; the results folder is the asset folder itself
        entries.append((read_results(folder), asset, asset, asset))

    append_to_cache(CACHE, entries)
    print(f"wrote {len(entries)} sessions to {RESULTS} and their cache to {CACHE}")
    make_many(template)
    print(f"wrote the 42-session cache to {MANY}")
    make_insights(template)
    print(f"wrote the 210-session insights cache to {INSIGHTS}")


if __name__ == "__main__":
    main()
