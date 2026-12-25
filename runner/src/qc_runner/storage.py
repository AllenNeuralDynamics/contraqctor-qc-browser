"""Results folders and the cache on object storage.

contraqctor writes and reads QC results on local disk only. When the output is a URL (``s3://...``), the runner works on
a temporary local copy, removed as soon as it is done, and copies the files from and to the output here.
"""

import logging
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from contraqctor.qc.results import read_manifest

logger = logging.getLogger(__name__)

MANIFEST = "manifest.json"
RESULTS = "results.json"


def _as_path(location: Any) -> Any:
    """Returns ``location`` as a path: a ``UPath`` for a URL string, a ``Path`` for any other string."""
    if isinstance(location, str):
        if "://" in location:
            from upath import UPath

            return UPath(location)
        return Path(location)
    if isinstance(location, os.PathLike) and not hasattr(location, "read_bytes"):
        return Path(location)
    return location


@contextmanager
def temporary_folder() -> Iterator[Path]:
    """A local folder that is deleted, with everything in it, on the way out (also after an error)."""
    with tempfile.TemporaryDirectory(prefix="qc-runner-", ignore_cleanup_errors=True) as folder:
        yield Path(folder)


def _copy(source: Any, target: Any) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(source.read_bytes())


def publish_results(source: Path, target: Any) -> None:
    """Replaces the results folder ``target`` with the local one: ``results.json`` is written after the files it refers
    to, and files left from an earlier run are deleted last."""
    names = [path.relative_to(source).as_posix() for path in source.rglob("*") if path.is_file()]
    for name in sorted(names, key=lambda name: name == RESULTS):
        _copy(source / name, target.joinpath(*name.split("/")))
    old = [path for path in target.rglob("*") if path.is_file()]
    for path in old:
        if path.relative_to(target).as_posix() not in names:
            path.unlink(missing_ok=True)


def _fetch_manifest(cache: Any, folder: Path) -> dict[str, Any]:
    try:
        _copy(cache / MANIFEST, folder / MANIFEST)
    except FileNotFoundError:
        pass  # no cache yet: contraqctor starts an empty one
    return read_manifest(folder)


def read_cache_manifest(cache: Any) -> dict[str, Any]:
    """contraqctor's ``read_manifest`` for a cache that may be on object storage."""
    if isinstance(cache, Path):
        return read_manifest(cache)
    with temporary_folder() as folder:
        return _fetch_manifest(cache, folder)


def _listed(manifest: dict[str, Any]) -> set[str]:
    return {part for parts in manifest["tables"].values() for part in parts}


def _known(manifest: dict[str, Any]) -> set[str]:
    """Every part the manifest mentions, retired ones included."""
    retired = (item.get("path") for item in manifest["retired"] if isinstance(item, dict))
    return _listed(manifest) | {path for path in retired if isinstance(path, str)}


@contextmanager
def local_cache(location: Any, *, with_parts: bool) -> Iterator[Path]:
    """A local copy of the cache to update with contraqctor; on a clean exit the changes are copied back.

    ``with_parts`` also copies the parts the manifest lists (a compaction reads them, an append does not). New parts
    are uploaded before the manifest that lists them, and the parts it no longer mentions are deleted last, so a reader
    never follows the manifest to a missing file. After an error nothing is copied back. A cache on local disk is used
    in place.
    """
    cache = _as_path(location)
    if isinstance(cache, Path):
        yield cache
        return
    with temporary_folder() as folder:
        before = _fetch_manifest(cache, folder)
        if with_parts:
            for part in _listed(before):
                _copy(cache.joinpath(*part.split("/")), folder / part)
        yield folder
        after = read_manifest(folder)
        for part in sorted(_listed(after) - _listed(before)):
            _copy(folder / part, cache.joinpath(*part.split("/")))
        _copy(folder / MANIFEST, cache / MANIFEST)
        for part in sorted(_known(before) - _known(after)):
            try:
                cache.joinpath(*part.split("/")).unlink(missing_ok=True)
            except OSError as error:
                logger.warning("Could not delete the retired cache part %s: %s.", part, error)
