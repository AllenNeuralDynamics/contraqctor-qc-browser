"""Tests of the run lock, the write probe and their stores."""

import datetime
import json

import pytest

from qc_runner import lock
from qc_runner.lock import LOCK_FILE, FsspecStore, LocalStore, LockLost, RunLock, probe, store_for

HOUR = datetime.timedelta(hours=1)


def write_lock(folder, heartbeat: datetime.datetime) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    content = {"host": "other", "pid": 1, "started": heartbeat.isoformat(), "heartbeat": heartbeat.isoformat()}
    (folder / LOCK_FILE).write_text(json.dumps(content))


def test_lock_is_created_with_host_pid_and_times(tmp_path):
    run_lock = RunLock(LocalStore(tmp_path / "cache"), 6 * HOUR)

    assert run_lock.acquire()

    content = json.loads((tmp_path / "cache" / LOCK_FILE).read_text())
    assert {"host", "pid", "started", "heartbeat"} <= content.keys()


def test_a_held_lock_is_not_taken(tmp_path):
    store = LocalStore(tmp_path)
    first = RunLock(store, 6 * HOUR)
    assert first.acquire()

    assert not RunLock(store, 6 * HOUR).acquire()

    first.release()
    assert RunLock(store, 6 * HOUR).acquire()


def test_a_stale_lock_is_taken_over_with_a_warning(tmp_path, caplog):
    write_lock(tmp_path, datetime.datetime.now(datetime.UTC) - 7 * HOUR)
    run_lock = RunLock(LocalStore(tmp_path), 6 * HOUR)

    assert run_lock.acquire()

    assert json.loads((tmp_path / LOCK_FILE).read_text())["token"] == run_lock.token
    assert any(record.levelname == "WARNING" and "stale" in record.getMessage() for record in caplog.records)


def test_an_unreadable_lock_is_taken_over(tmp_path):
    (tmp_path / LOCK_FILE).write_text("not json")

    assert RunLock(LocalStore(tmp_path), 6 * HOUR).acquire()


def test_refresh_updates_the_heartbeat(tmp_path, monkeypatch):
    run_lock = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert run_lock.acquire()
    later = datetime.datetime.now(datetime.UTC) + HOUR
    monkeypatch.setattr(lock, "_now", lambda: later)

    run_lock.refresh()

    assert json.loads((tmp_path / LOCK_FILE).read_text())["heartbeat"] == later.isoformat()


def test_refresh_of_a_lock_taken_over_raises_and_release_keeps_the_other_lock(tmp_path):
    run_lock = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert run_lock.acquire()
    write_lock(tmp_path, datetime.datetime.now(datetime.UTC))

    with pytest.raises(LockLost):
        run_lock.refresh()
    run_lock.release()

    assert (tmp_path / LOCK_FILE).exists()


def test_probe_leaves_nothing_behind(tmp_path):
    probe(LocalStore(tmp_path / "cache"))

    assert list((tmp_path / "cache").iterdir()) == []


def _content(folder):
    return json.loads((folder / LOCK_FILE).read_text())


def test_release_deletes_the_lock_and_a_second_lock_takes_the_folder(tmp_path):
    first = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert first.acquire()
    first.release()
    assert not (tmp_path / LOCK_FILE).exists()

    second = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert second.acquire()
    assert _content(tmp_path)["token"] == second.token


def test_a_live_lock_is_refused_and_a_stale_or_unparseable_one_is_taken(tmp_path):
    first = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert first.acquire()
    assert not RunLock(LocalStore(tmp_path), 6 * HOUR).acquire()

    write_lock(tmp_path, datetime.datetime.now(datetime.UTC) - 7 * HOUR)
    stale = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert stale.acquire() and _content(tmp_path)["token"] == stale.token

    (tmp_path / LOCK_FILE).write_text("not json")
    garbled = RunLock(LocalStore(tmp_path), 6 * HOUR)
    assert garbled.acquire() and _content(tmp_path)["token"] == garbled.token


class RecordingFs:
    """An fsspec-like filesystem that records ``pipe_file`` calls and refuses a create of an existing file."""

    def __init__(self):
        self.files: dict[str, bytes] = {}
        self.calls: list[tuple[str, dict]] = []

    def pipe_file(self, path, data, **kwargs):
        self.calls.append((path, kwargs))
        if kwargs.get("mode") == "create" and path in self.files:
            raise FileExistsError(path)
        self.files[path] = data

    def cat_file(self, path):
        try:
            return self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None

    def rm_file(self, path):
        try:
            del self.files[path]
        except KeyError:
            raise FileNotFoundError(path) from None


def test_fsspec_store_creates_the_lock_with_a_conditional_write():
    fs = RecordingFs()
    store = FsspecStore(fs, "bucket/out/cache/")

    assert store.create(LOCK_FILE, b"{}")
    assert not store.create(LOCK_FILE, b"{}")

    assert fs.calls[0] == (f"bucket/out/cache/{LOCK_FILE}", {"mode": "create"})


def test_s3fs_create_mode_is_a_put_with_if_none_match(monkeypatch):
    """s3fs turns ``mode="create"`` into ``PutObject(..., IfNoneMatch="*")``."""
    s3fs = pytest.importorskip("s3fs")
    calls = []

    async def call_s3(self, method, *args, **kwargs):
        calls.append((method, kwargs))
        return {}

    monkeypatch.setattr(s3fs.S3FileSystem, "_call_s3", call_s3)
    fs = s3fs.S3FileSystem(anon=True, skip_instance_cache=True)

    FsspecStore(fs, "bucket/out/cache").create(LOCK_FILE, b"{}")

    assert calls == [
        ("put_object", {"Bucket": "bucket", "Key": f"out/cache/{LOCK_FILE}", "Body": b"{}", "IfNoneMatch": "*"})
    ]


def test_store_for_picks_the_store(tmp_path):
    assert isinstance(store_for(str(tmp_path)), LocalStore)
    store = store_for("memory://bucket/out/cache")
    assert isinstance(store, FsspecStore)
    assert store.create(LOCK_FILE, b"{}")
    assert not store.create(LOCK_FILE, b"{}")
    store.write(LOCK_FILE, b"x")
    assert store.read(LOCK_FILE) == b"x"


def test_probe_and_lock_delete_what_they_wrote():
    fs = RecordingFs()
    store = FsspecStore(fs, "bucket/out/cache")

    probe(store)
    assert fs.files == {}
    assert len(fs.calls) == 1 and fs.calls[0][0].startswith(f"bucket/out/cache/{lock.PROBE_PREFIX}")

    run_lock = RunLock(store, 6 * HOUR)
    assert run_lock.acquire()
    assert list(fs.files) == [f"bucket/out/cache/{LOCK_FILE}"]
    run_lock.release()

    assert fs.files == {}
