"""The sessions found to be acquired with a version the platform's pipeline does not support, once their version was
inferred from the session itself (the metadata gave none).

They are kept in ``<output>/cache/runner-unsupported.json``, a JSON object of session_id to version, so the next pass
does not open them again: ``qc-runner run`` fills in their version from it and leaves them out like any session of an
unsupported version, and the service counts them in the status page. A session is never written to the QC cache for
this. The file is written only by ``qc-runner run``, under the run lock.
"""

import dataclasses
import json
import logging
from collections.abc import Iterable, Mapping

from qc_runner.discover import SessionRow
from qc_runner.lock import store_for

logger = logging.getLogger(__name__)

SIDECAR = "runner-unsupported.json"


def read_unsupported(cache_root: str) -> dict[str, str]:
    """The sessions recorded as unsupported, session_id to version; ``{}`` when there is no sidecar yet, or when it
    cannot be read or parsed (logged as a WARNING: those sessions are inferred again rather than failing the pass)."""
    try:
        data = store_for(cache_root).read(SIDECAR)
        if data is None:
            return {}
        found = json.loads(data)
        if not isinstance(found, dict):
            raise ValueError("expected a JSON object")
    except Exception as error:
        logger.warning(
            "Could not read %s in %s (%s: %s); treating it as empty.", SIDECAR, cache_root, type(error).__name__, error
        )
        return {}
    return {str(session_id): str(version) for session_id, version in found.items()}


def add_unsupported(cache_root: str, found: Mapping[str, str]) -> None:
    """Merges ``found`` (session_id to version) into the sidecar; writes nothing when ``found`` is empty."""
    if not found:
        return
    merged = {**read_unsupported(cache_root), **{str(key): str(value) for key, value in found.items()}}
    data = json.dumps(dict(sorted(merged.items())), indent=1).encode("utf-8")
    store_for(cache_root).write(SIDECAR, data)


def with_unsupported(rows: Iterable[SessionRow], unsupported: Mapping[str, str]) -> list[SessionRow]:
    """The rows, with the recorded version filled in for those that have none."""
    return [
        dataclasses.replace(row, version=unsupported[row.session_id])
        if row.version is None and row.session_id in unsupported
        else row
        for row in rows
    ]
