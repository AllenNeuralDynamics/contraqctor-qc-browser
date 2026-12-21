"""The run lock that keeps two passes from overlapping, and the write probe of the cache folder.

Nothing here ever deletes an object: the runner's AWS role has no ``s3:DeleteObject``, so the ``Store`` interface has
no delete at all.

The lock is a small JSON file, ``<output>/cache/runner.lock``, holding the host, pid, start time and heartbeat time
of the pass that holds it. It is created only if absent: with ``open(..., "x")`` for a local folder, and with a
conditional ``PutObject`` (``IfNoneMatch="*"``, through s3fs's ``pipe_file(..., mode="create")``) on S3. Releasing
the lock rewrites the file with a ``"released"`` time (the host, pid, start and token stay, so the status page can say
who ran last). A released lock, or one whose heartbeat is older than the stale limit (the pass that held it is
assumed dead), is taken over by overwriting the file and reading it back.

That takeover is not atomic: two passes that find the lock free at the same moment both write it, and the last write
wins. Each reads the file back and only the one whose token is there proceeds; S3 is read-after-write consistent. A
pass that still loses the race finds out at its next ``refresh()``, which raises ``LockLost``.

The file operations go through the small ``Store`` interface (``LocalStore`` and ``FsspecStore``), so tests use local
folders.
"""

import datetime
import json
import logging
import os
import socket
import uuid
from pathlib import Path
from typing import Any, Protocol

logger = logging.getLogger(__name__)

LOCK_FILE = "runner.lock"
PROBE_FILE = ".runner-probe"


class Store(Protocol):
    """The few file operations on one folder that the lock and the probe need."""

    def create(self, name: str, data: bytes) -> bool:
        """Writes ``name`` only if it does not exist, atomically; returns False if it exists."""

    def write(self, name: str, data: bytes) -> None:
        """Writes ``name``, replacing it if it exists."""

    def read(self, name: str) -> bytes | None:
        """Returns the content of ``name``, or None if it does not exist."""


class LocalStore:
    """A local folder, created on the first write."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def __repr__(self) -> str:
        return f"LocalStore({str(self.folder)!r})"

    def create(self, name: str, data: bytes) -> bool:
        self.folder.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.folder / name, "xb") as file:
                file.write(data)
        except FileExistsError:
            return False
        return True

    def write(self, name: str, data: bytes) -> None:
        """Writes a temporary file and moves it over ``name``, so a crash never leaves ``name`` truncated."""
        self.folder.mkdir(parents=True, exist_ok=True)
        temporary = self.folder / f".{name}.{uuid.uuid4().hex}.tmp"
        try:
            temporary.write_bytes(data)
            os.replace(temporary, self.folder / name)
        finally:
            temporary.unlink(missing_ok=True)

    def read(self, name: str) -> bytes | None:
        try:
            return (self.folder / name).read_bytes()
        except FileNotFoundError:
            return None


class FsspecStore:
    """A folder of an fsspec filesystem. On S3, ``create`` is a conditional ``PutObject`` (``IfNoneMatch="*"``)."""

    def __init__(self, fs: Any, folder: str):
        self.fs = fs
        self.folder = folder.rstrip("/")

    def __repr__(self) -> str:
        return f"FsspecStore({type(self.fs).__name__}, {self.folder!r})"

    def _key(self, name: str) -> str:
        return f"{self.folder}/{name}"

    def create(self, name: str, data: bytes) -> bool:
        try:
            self.fs.pipe_file(self._key(name), data, mode="create")
        except FileExistsError:
            return False
        return True

    def write(self, name: str, data: bytes) -> None:
        self.fs.pipe_file(self._key(name), data)

    def read(self, name: str) -> bytes | None:
        try:
            return self.fs.cat_file(self._key(name))
        except FileNotFoundError:
            return None


def store_for(location: str) -> Store:
    """Returns the store of a folder given as a local path or a URL (``s3://...``)."""
    if "://" in location:
        from upath import UPath

        path = UPath(location)
        return FsspecStore(path.fs, path.path)
    return LocalStore(Path(location))


def probe(store: Store) -> None:
    """Overwrites a small fixed file, so a pass that cannot write its output fails before it starts.

    Raises:
        Exception: Whatever the store raises.
    """
    store.write(PROBE_FILE, _now().isoformat().encode())


class LockLost(RuntimeError):
    """The lock file no longer holds this pass's lock (another pass took it over)."""


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


class RunLock:
    """The run lock in ``store``: ``acquire`` it, ``refresh`` its heartbeat, then ``release`` it.

    Args:
        store: The folder of the lock (the cache folder).
        stale_after: How old a heartbeat may be before the lock is taken over.
    """

    def __init__(self, store: Store, stale_after: datetime.timedelta):
        self.store = store
        self.stale_after = stale_after
        self.token = uuid.uuid4().hex
        self.started = _now()
        self.held = False

    def _content(self) -> bytes:
        content = {
            "host": socket.gethostname(),
            "pid": os.getpid(),
            "started": self.started.isoformat(),
            "heartbeat": _now().isoformat(),
            "token": self.token,
        }
        return json.dumps(content).encode()

    def _current(self) -> dict[str, Any] | None:
        """The lock file's content; ``{}`` if it cannot be parsed, None if there is no lock file."""
        data = self.store.read(LOCK_FILE)
        if data is None:
            return None
        try:
            content = json.loads(data)
        except ValueError:
            return {}
        return content if isinstance(content, dict) else {}

    def acquire(self) -> bool:
        """Takes the lock; returns False, after logging who holds it, if a live pass holds it.

        A released lock is taken over silently; one whose heartbeat is older than ``stale_after`` (or that cannot be
        read) is taken over with a warning.
        """
        if self.store.create(LOCK_FILE, self._content()):
            self.held = True
            return True
        current = self._current()
        if current is None:  # vanished between the create and the read
            if self.store.create(LOCK_FILE, self._content()):
                self.held = True
                return True
            logger.info("Another pass took the run lock first; exiting.")
            return False
        if current.get("released"):
            logger.debug(
                "Taking over the released run lock (last held by host %s, pid %s).",
                current.get("host"),
                current.get("pid"),
            )
        else:
            try:
                heartbeat = datetime.datetime.fromisoformat(current["heartbeat"])
            except (KeyError, TypeError, ValueError):
                heartbeat = None
            if heartbeat is not None and _now() - heartbeat < self.stale_after:
                logger.info(
                    "Another pass holds the run lock (host %s, pid %s, started %s, heartbeat %s); exiting.",
                    current.get("host"),
                    current.get("pid"),
                    current.get("started"),
                    current.get("heartbeat"),
                )
                return False
            logger.warning(
                "Taking over a stale run lock (host %s, pid %s, started %s, heartbeat %s; stale after %s).",
                current.get("host"),
                current.get("pid"),
                current.get("started"),
                current.get("heartbeat"),
                self.stale_after,
            )
        self.store.write(LOCK_FILE, self._content())
        after = self._current()
        if after is not None and after.get("token") == self.token:
            self.held = True
            return True
        logger.info("Another pass took the run lock first; exiting.")
        return False

    def refresh(self) -> None:
        """Updates the heartbeat.

        Raises:
            LockLost: If the lock file no longer holds this pass's lock.
        """
        current = self._current()
        if current is None or current.get("token") != self.token:
            self.held = False
            raise LockLost(f"The run lock in {self.store!r} was taken over by another pass: {current}.")
        self.store.write(LOCK_FILE, self._content())

    def release(self) -> None:
        """Marks the lock file released (it is never deleted) if it still holds this pass's lock."""
        if not self.held:
            return
        self.held = False
        current = self._current()
        if current is not None and current.get("token") == self.token:
            current["released"] = _now().isoformat()
            self.store.write(LOCK_FILE, json.dumps(current).encode())
