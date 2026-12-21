"""The backlog, the snapshot and the older-runner detection of the service."""

import dataclasses
import datetime
import threading
import time
from pathlib import Path

from service_fakes import cached, day, platform, row, snapshot, write_cache

from qc_runner.service.stats import (
    NEW,
    QUEUED,
    RUNNER_ERROR,
    Snapshots,
    backlog,
    load_snapshot,
    older_runner,
    problems_by_rig,
    read_cache_sessions,
    unsupported_versions,
)


def test_backlog_is_pending_supported_mounted_newest_first(tmp_path):
    vrf = platform(tmp_path)
    snap = snapshot(
        [
            row("done", "1.3.2", day(1)),
            row("new-old", "1.3.2", day(2)),
            row("new", "1.4.0", day(9)),
            row("rc", "1.0.0-rc6", day(5)),
            row("too-old", "0.5.2", day(8)),
            row("no-version", None, day(3)),
            row("undated", "1.1.0", None),
            row("elsewhere", "1.3.2", day(7), bucket="s3://other-bucket/"),
        ],
        [cached("done")],
    )
    items = backlog(vrf, snap)
    # no-version (no version, none inferred) is not pending.
    assert [item.session_id for item in items] == ["new", "rc", "new-old", "undated"]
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
            row("older", "1.0.1", day(3)),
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


def test_the_snapshot_takes_versions_from_the_rows_and_the_unsupported_sidecar(tmp_path, monkeypatch):
    from qc_runner.unsupported import add_unsupported

    rows = [row("a", "1.3.2", day(1)), row("b", None, day(2)), row("c", None, day(3))]
    vrf = platform(tmp_path)
    monkeypatch.setattr(type(vrf), "read_sessions", lambda self: rows)
    write_cache(Path(vrf.cache), [("a", day(4), "0.6.1")])
    add_unsupported(vrf.cache, {"b": "0.5.2"})

    snap = load_snapshot(vrf)

    assert snap.error is None
    assert snap.unsupported == {"b": "0.5.2"}
    assert snap.session_versions() == {"a": "1.3.2", "b": "0.5.2", "c": None}
    # c has no version and vr-foraging infers none: it is not pending.
    assert [item.session_id for item in backlog(vrf, snap)] == []
    inferring = dataclasses.replace(vrf, version_inference="fake_pipelines:infers_1_3_6")
    assert [item.session_id for item in backlog(inferring, snap)] == ["c"]
    assert unsupported_versions(vrf, snap) == {"0.5.2": 1}


def test_a_failed_query_is_kept_as_the_snapshot_error(tmp_path, monkeypatch):
    vrf = platform(tmp_path)

    def failing(self):
        raise RuntimeError("Could not query the metadata database")

    monkeypatch.setattr(type(vrf), "read_sessions", failing)
    snap = load_snapshot(vrf)
    assert snap.rows == [] and "Could not query the metadata database" in snap.error


def test_expire_keeps_the_load_time(tmp_path):
    vrf = platform(tmp_path)
    snapshots = Snapshots({vrf.id: vrf}, loader=lambda p: snapshot([]))
    first = snapshots.load(vrf.id)
    loaded = first.loaded
    snapshots.expire(vrf.id)
    assert first.loaded == loaded and first.stale
