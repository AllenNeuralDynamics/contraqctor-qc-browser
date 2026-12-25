"""The runner with its output on object storage, which contraqctor cannot read or write itself."""

import datetime
import json
import tempfile
import uuid
from pathlib import Path

import pytest
from contraqctor.qc.base import Result, Status
from contraqctor.qc.results import append_to_cache, compact_cache, read_results, write_results
from upath import UPath

from qc_runner.discover import processed_session_ids
from qc_runner.storage import local_cache, publish_results, read_cache_manifest


@pytest.fixture
def remote():
    root = UPath(f"memory://qc-{uuid.uuid4().hex}")
    assert not isinstance(root, Path)
    return root


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    """The temporary folder of the test, which must be empty again at the end."""
    folder = tmp_path / "scratch"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    yield folder
    assert list(folder.iterdir()) == []


def _results(folder):
    result = Result(status=Status.PASSED, result=None, test_name="t", suite_name="s", message="ok")
    write_results({"g": [result]}, folder)
    return read_results(folder)


def _files(root):
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _append(cache, results, session_id):
    with local_cache(cache, with_parts=False) as folder:
        append_to_cache(folder, [(results, session_id, session_id, session_id)])


def test_append_and_compact_a_remote_cache(tmp_path, remote):
    cache = remote / "cache"
    results = _results(tmp_path / "r")
    assert processed_session_ids(cache) == set()
    _append(cache, results, "s1")
    _append(cache, results, "s2")
    replaced = {part for parts in read_cache_manifest(cache)["tables"].values() for part in parts}

    with local_cache(cache, with_parts=True) as folder:
        compact_cache(folder)
    assert processed_session_ids(cache) == {"s1", "s2"}
    assert len(read_cache_manifest(cache)["tables"]["sessions"]) == 1
    assert replaced <= _files(cache), "replaced parts stay until they have been retired long enough"

    with local_cache(cache, with_parts=True) as folder:
        compact_cache(folder, retire_after=datetime.timedelta(0))
    assert processed_session_ids(cache) == {"s1", "s2"}
    assert not replaced & _files(cache), "expired parts are deleted from the remote cache"


def test_a_failed_update_leaves_the_remote_cache_untouched(tmp_path, remote):
    cache = remote / "cache"
    results = _results(tmp_path / "r")
    _append(cache, results, "s1")
    before = _files(cache), (cache / "manifest.json").read_bytes()
    with pytest.raises(RuntimeError, match="boom"), local_cache(cache, with_parts=True) as folder:
        append_to_cache(folder, [(results, "s2", "s2", "s2")])
        raise RuntimeError("boom")
    assert (_files(cache), (cache / "manifest.json").read_bytes()) == before


def test_publishing_replaces_an_earlier_run(tmp_path, remote):
    source, target = tmp_path / "r", remote / "asset"
    _results(source)
    (target / "assets").mkdir(parents=True)
    (target / "assets" / "old.png").write_bytes(b"old")
    (target / "results.json").write_text("{}")
    (source / "assets" / "new.png").write_bytes(b"new")
    publish_results(source, target)
    assert _files(target) == {"results.json", "assets/new.png"}
    assert json.loads((target / "results.json").read_text()) == json.loads((source / "results.json").read_text())
