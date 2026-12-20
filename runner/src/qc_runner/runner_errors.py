"""The sessions a pass could not process (runner errors, memory stops included), with when and why, so the automatic
passes retry each one at most once per ``--retry-after-hours``.

They are kept in ``<output>/cache/runner-errors.json``, next to ``runner-unsupported.json``: a JSON object of
session_id to ``{"at": <ISO time>, "reason": <text>}``, the latest runner error of each session. ``qc-runner run``
writes it under the run lock at the end of a pass that ran to its end (each write replaces the whole object at once:
an S3 put, or a rename on a local disk), and drops the sessions it has since processed. The runner errors of a pass
that processed nothing are not recorded, memory stops excepted: then the runner itself is failing, and its sessions
are tried again as soon as it works. Sessions named for a retry (``--retry``, ``--retry-file``) are never
held back by it.
"""

import datetime
import json
import logging
from collections.abc import Iterable, Mapping

from qc_runner.lock import store_for

logger = logging.getLogger(__name__)

SIDECAR = "runner-errors.json"
REASON_CHARS = 200


def read_runner_errors(cache_root: str) -> dict[str, dict[str, str]]:
    """The recorded runner errors, session_id to ``{"at", "reason"}``; ``{}`` when there is no sidecar yet, or when it
    cannot be read or parsed (logged as a WARNING: those sessions are then retried at once)."""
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
    return {
        str(session_id): {"at": str(entry.get("at", "")), "reason": str(entry.get("reason", ""))}
        for session_id, entry in found.items()
        if isinstance(entry, dict)
    }


def record_runner_errors(
    cache_root: str, errors: Mapping[str, str], at: datetime.datetime, processed: Iterable[str] = ()
) -> None:
    """Merges ``errors`` (session_id to reason, all at ``at``) into the sidecar and drops the ``processed`` sessions;
    writes nothing when that changes nothing."""
    processed = set(processed)
    if not errors and not processed:
        return
    current = read_runner_errors(cache_root)
    merged = {session_id: entry for session_id, entry in current.items() if session_id not in processed}
    stamp = at.astimezone(datetime.UTC).isoformat()
    merged.update({str(key): {"at": stamp, "reason": str(value)[:REASON_CHARS]} for key, value in errors.items()})
    if merged == current:
        return
    data = json.dumps(dict(sorted(merged.items())), indent=1).encode("utf-8")
    store_for(cache_root).write(SIDECAR, data)


def held_back(recorded: Mapping[str, Mapping[str, str]], after: datetime.timedelta, now: datetime.datetime) -> set[str]:
    """The sessions whose latest runner error is newer than ``after`` (not to be retried yet). An entry whose time
    cannot be read is not held back."""
    held = set()
    for session_id, entry in recorded.items():
        try:
            at = datetime.datetime.fromisoformat(entry.get("at", ""))
        except ValueError:
            continue
        if at.tzinfo is None:
            at = at.replace(tzinfo=datetime.UTC)
        if now - at < after:
            held.add(session_id)
    return held
