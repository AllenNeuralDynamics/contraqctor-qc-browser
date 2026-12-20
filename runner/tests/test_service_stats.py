"""The backlog, the version buckets and the older-runner detection of the service."""

import datetime
import threading
import time

import pyarrow as pa
import pyarrow.parquet as pq
from service_fakes import cached, day, platform, row, snapshot, write_cache

from qc_runner.service.stats import (
    NEW,
    QUEUED,
    RUNNER_ERROR,
    Snapshots,
    backlog,
    older_runner,
    problems_by_rig,
    read_cache_sessions,
    read_versions,
    unsupported_versions,
    version_buckets,
)


def test_backlog_is_pending_supported_mounted_newest_first(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot(
        [
            row("done", "1.3.2", day(1)),
            row("new-old", "1.3.2", day(2)),
            row("new", "1.4.0", day(9)),
            row("rc", "0.6.0-rc1", day(5)),
            row("too-old", "0.5.2", day(8)),
            row("no-version", None, day(3)),
            row("undated", "1.1.0", None),
            row("elsewhere", "1.3.2", day(7), bucket="s3://other-bucket/"),
        ],
        [cached("done")],
    )
    items = backlog(vrf, snap)
    assert [item.session_id for item in items] == ["new", "rc", "no-version", "new-old", "undated"]
    assert {item.reason for item in items} == {NEW}
    assert items[0].as_json() == {
        "session_id": "new",
        "acquired": "2026-01-10T10:00:00+00:00",
        "version": "1.4.0",
        "why_waiting": "New",
    }
    with_unsupported = backlog(vrf, snap, include_unsupported=True)
    assert "too-old" in [item.session_id for item in with_unsupported]


def test_backlog_dedupes_sessions_and_says_why_each_waits(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot(
        [
            row("a", "1.3.2", day(1)),
            row("a", "1.3.2", day(4)),  # the same session twice: the newer row wins
            row("b", "1.3.2", day(2)),
            row("c", "1.3.2", day(3)),
            row("d", "1.3.2", day(5)),
        ],
        [cached("c")],
    )
    items = backlog(vrf, snap, queued={"c", "b"}, failing={"a", "b"})
    assert [(item.session_id, item.reason) for item in items] == [
        ("d", NEW),
        ("a", RUNNER_ERROR),
        ("c", QUEUED),
        ("b", QUEUED),
    ]
    assert items[1].date == day(4)


def _real_shaped_rows():
    """One session per version, in the proportions of the real table's major.minor counts."""
    counts = {"0.2.0": 16, "0.3.0": 660, "0.4.0": 1145, "0.5.2": 1732, "0.6.3-rc1": 2502, "1.0.0": 148}
    counts |= {"1.1.2": 680, "1.2.7": 1017, "1.3.6": 913, "1.4.0": 2}
    rows = []
    for version, count in counts.items():
        rows += [row(f"{version}-{index}", version, day(1)) for index in range(count)]
    return rows + [row("x", None, day(1))]


def test_version_buckets_group_like_the_mockup(tmp_path):
    vrf = platform(tmp_path)
    rows = _real_shaped_rows()
    done = [cached(r.session_id) for r in rows if r.version == "1.2.7"][:110] + [cached("0.6.3-rc1-0")]
    buckets = version_buckets(vrf, snapshot(rows, done), own_minor="1.4")
    assert [(b.name, b.sessions, b.label, b.supported) for b in buckets] == [
        ("1.4", 2, "Yes", True),
        ("1.0 to 1.3", 2758, "Yes", True),
        ("0.6", 2502, "Yes, through the v1 contract", True),
        ("0.2 to 0.5", 3553, "No", False),
        ("Unknown", 1, "Unknown", True),
    ]
    assert buckets[1].qc_done == 110
    assert round(buckets[1].share, 3) == 0.04
    assert buckets[2].as_json()["qc_done"] == 1
    ungrouped = version_buckets(vrf, snapshot(rows), group=False)
    assert [b.name for b in ungrouped][:3] == ["1.4", "1.3", "1.2"]


def test_unsupported_versions_counts_full_versions(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot([row("a", "0.5.2", day(1)), row("b", "0.5.2", day(1)), row("c", "1.0.0", day(1))])
    assert unsupported_versions(vrf, snap) == {"0.5.2": 2}


def test_older_runner_finds_sessions_qcd_by_another_contraqctor(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot(
        [
            row("current", "1.3.2", day(1)),
            row("old", "1.3.2", day(2)),
            row("older", "0.6.1", day(3)),
            row("unsupported-old", "0.4.0", day(4)),
            row("never", "1.3.2", day(5)),
        ],
        [
            cached("current", "0.6.1"),
            cached("old", "0.6.0"),
            cached("older", "0.5.0"),
            cached("unsupported-old", "0.5.0"),
            cached("not-in-table", "0.5.0"),
        ],
    )
    older = older_runner(vrf, snap, "0.6.1")
    assert older.session_ids == ["older", "old"]
    assert older.as_json() == {"sessions": 2, "versions": {"0.5.0": 1, "0.6.0": 1}}
    assert older_runner(vrf, snap, None).session_ids == []


def test_read_cache_sessions_keeps_the_latest_run(tmp_path):
    cache = tmp_path / "cache"
    assert read_cache_sessions(cache) == {}
    write_cache(cache, [("s1", day(1), "0.5.0"), ("s2", day(1), "0.6.1")])
    write_cache(cache, [("s1", day(3), "0.6.1")])
    sessions = read_cache_sessions(cache)
    assert sessions["s1"].contraqctor_version == "0.6.1"
    assert sessions["s1"].created == day(3)
    assert sessions["s2"].contract_version == "1.0.0"


def test_problems_by_rig_counts_new_failures():
    snap = snapshot(
        [],
        [
            cached("a", created=day(5), rig_name="4C", failed=2),
            cached("b", created=day(5), rig_name="4C", error=1),
            cached("c", created=day(5), rig_name="5A", failed=1),
            cached("d", created=day(5), rig_name="5A"),
            cached("e", created=day(1), rig_name="5A", failed=1),
        ],
    )
    assert problems_by_rig(snap, day(4)) == {"4C": 2, "5A": 1}


def test_snapshots_are_kept_then_refreshed_in_the_background(tmp_path):
    vrf = platform(tmp_path)
    calls = []
    release = threading.Event()

    def loader(p):
        calls.append(p.id)
        release.wait(5)
        return snapshot([row("a", "1.3.2", day(1))])

    loaded = []
    snapshots = Snapshots({vrf.id: vrf}, datetime.timedelta(minutes=5), loader, lambda p, s: loaded.append(s))
    assert snapshots.get(vrf.id) is None  # never waits; the first load starts in the background
    assert snapshots.loading(vrf.id)
    release.set()
    first = snapshots.load(vrf.id)
    assert first is not None and len(loaded) == 1
    assert snapshots.get(vrf.id) is first and calls == ["vr-foraging"]
    snapshots.expire(vrf.id)
    assert snapshots.get(vrf.id) is first  # the old one, while the refresh runs
    while snapshots.loading(vrf.id):
        time.sleep(0.01)
    assert calls == ["vr-foraging", "vr-foraging"]


def test_versions_count_every_row_of_the_table(tmp_path):
    rows = [
        {"session_id": "a", "dataset_version": "1.3.2", "raw_s3_location": "s3://aind-open-data/a"},
        {"session_id": "b", "dataset_version": "1.3.2", "raw_s3_location": None},  # the runner cannot process it
        {"session_id": "c", "dataset_version": " ", "raw_s3_location": None},
    ]
    path = tmp_path / "t.parquet"
    pq.write_table(pa.Table.from_pylist(rows), path)
    versions = read_versions(str(path), "dataset_version")
    assert versions == {"a": "1.3.2", "b": "1.3.2", "c": None}
    vrf = platform(tmp_path)
    snap = snapshot([row("a", "1.3.2", day(1))], [cached("a")])
    snap.versions = versions
    buckets = version_buckets(vrf, snap)
    assert [(b.name, b.sessions, b.qc_done) for b in buckets] == [("1.3", 2, 1), ("Unknown", 1, 0)]


def test_expire_keeps_the_load_time(tmp_path):
    vrf = platform(tmp_path)
    snapshots = Snapshots({vrf.id: vrf}, loader=lambda p: snapshot([]))
    first = snapshots.load(vrf.id)
    loaded = first.loaded
    snapshots.expire(vrf.id)
    assert first.loaded == loaded and first.stale
