"""The sidecar of sessions whose inferred version the platform's pipeline does not support."""

import json

from qc_runner.discover import SessionRow
from qc_runner.unsupported import SIDECAR, add_unsupported, read_unsupported, with_unsupported


def test_unsupported_sidecar_roundtrip(tmp_path):
    cache = str(tmp_path / "out" / "cache")
    assert read_unsupported(cache) == {}

    add_unsupported(cache, {"a": "0.5.0"})
    add_unsupported(cache, {"b": "0.4.0"})

    assert read_unsupported(cache) == {"a": "0.5.0", "b": "0.4.0"}
    assert json.loads((tmp_path / "out" / "cache" / SIDECAR).read_text(encoding="utf-8")) == {
        "a": "0.5.0",
        "b": "0.4.0",
    }


def test_adding_nothing_writes_nothing(tmp_path):
    cache = tmp_path / "cache"
    add_unsupported(str(cache), {})
    assert not (cache / SIDECAR).exists()


def test_with_unsupported_fills_in_missing_versions_only():
    rows = [
        SessionRow("a", "s3://b/a", "a", None, None, None),
        SessionRow("b", "s3://b/b", "b", None, None, "1.3.6"),
    ]
    merged = {row.session_id: row.version for row in with_unsupported(rows, {"a": "0.5.0", "b": "0.4.0"})}
    assert merged == {"a": "0.5.0", "b": "1.3.6"}


def test_an_unreadable_sidecar_is_empty_with_a_warning(tmp_path, caplog):
    cache = tmp_path / "cache"
    cache.mkdir()
    (cache / SIDECAR).write_text('{"a": "0.5', encoding="utf-8")
    assert read_unsupported(str(cache)) == {}
    assert SIDECAR in caplog.text


def test_a_failed_local_write_leaves_the_sidecar_whole(tmp_path, monkeypatch):
    import os

    import pytest

    cache = tmp_path / "cache"
    add_unsupported(str(cache), {"a": "0.5.0"})

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", broken)
    with pytest.raises(OSError):
        add_unsupported(str(cache), {"b": "0.4.0"})
    monkeypatch.undo()
    assert read_unsupported(str(cache)) == {"a": "0.5.0"}
    assert [path.name for path in cache.iterdir()] == [SIDECAR]
