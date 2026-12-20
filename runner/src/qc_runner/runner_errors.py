"""The sessions a pass could not process (runner errors, memory stops included), and their automatic retries.

They are kept in ``<output>/cache/runner-errors.json``, next to ``runner-unsupported.json``: a JSON object of
session_id to ``{"attempts": n, "last": <ISO time>, "reason": <text>, "flagged": bool}``. ``qc-runner run`` writes it
under the run lock at the end of a pass that ran to its end (each write replaces the whole object at once: an S3 put,
or a rename on a local disk), and drops the sessions it has since processed.

With ``--back-off`` (the service's automatic passes and Run now), a session that failed ``attempts`` times is retried
only once ``RETRY_BASE_MINUTES * 2 ** (attempts - 1)`` minutes have passed since its last failure: 15, 30, then 60
minutes after the 1st, 2nd and 3rd failure. When the ``MAX_AUTO_RETRIES``-th automatic retry fails too (the
``MAX_AUTO_RETRIES + 1``-th failure in all), the session is flagged and never retried automatically again. Sessions in
back-off or flagged are left out of the selection, so a pass moves on to older sessions instead of being blocked by
broken ones. Only a manual retry (``--retry``, or a run without ``--back-off``: the status page's Retry buttons)
resets a session: its flag is cleared and its attempts start again from 0.
"""

import datetime
import json
import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from qc_runner.lock import store_for

logger = logging.getLogger(__name__)

SIDECAR = "runner-errors.json"
REASON_CHARS = 200
RETRY_BASE_MINUTES = 15
MAX_AUTO_RETRIES = 3


@dataclass(frozen=True)
class RunnerError:
    attempts: int
    last: datetime.datetime | None
    reason: str
    flagged: bool = False

    def as_json(self) -> dict:
        return {
            "attempts": self.attempts,
            "last": self.last.isoformat() if self.last is not None else None,
            "reason": self.reason,
            "flagged": self.flagged,
        }

    def retry_at(self) -> datetime.datetime | None:
        """When an automatic retry is allowed again; None when flagged (never) or when the time cannot be read."""
        if self.flagged or self.last is None:
            return None
        return self.last + datetime.timedelta(minutes=RETRY_BASE_MINUTES * 2 ** max(self.attempts - 1, 0))

    def held_at(self, now: datetime.datetime) -> bool:
        """Whether the automatic passes leave the session out at ``now``."""
        if self.flagged:
            return True
        retry_at = self.retry_at()
        return retry_at is not None and now < retry_at


def _time(value: object) -> datetime.datetime | None:
    try:
        parsed = datetime.datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=datetime.UTC)


def parse_runner_errors(data: bytes | str) -> dict[str, RunnerError]:
    """The sidecar's entries; entries that cannot be read are skipped.

    Raises:
        ValueError: If it is not a JSON object.
    """
    found = json.loads(data)
    if not isinstance(found, dict):
        raise ValueError("expected a JSON object")
    errors = {}
    for session_id, entry in found.items():
        if not isinstance(entry, dict):
            continue
        attempts = entry.get("attempts", 1)
        errors[str(session_id)] = RunnerError(
            attempts=attempts if isinstance(attempts, int) and attempts >= 0 else 1,
            last=_time(entry.get("last")),
            reason=str(entry.get("reason", "")),
            flagged=entry.get("flagged") is True,
        )
    return errors


def read_runner_errors(cache_root: str) -> dict[str, RunnerError]:
    """The recorded runner errors; ``{}`` when there is no sidecar yet, or when it cannot be read or parsed (logged as
    a WARNING: those sessions are then retried at once)."""
    try:
        data = store_for(cache_root).read(SIDECAR)
        if data is None:
            return {}
        return parse_runner_errors(data)
    except Exception as error:
        logger.warning(
            "Could not read %s in %s (%s: %s); treating it as empty.", SIDECAR, cache_root, type(error).__name__, error
        )
        return {}


def record_runner_errors(
    cache_root: str,
    errors: Mapping[str, str],
    at: datetime.datetime,
    processed: Iterable[str] = (),
    reset: Iterable[str] = (),
) -> None:
    """Updates the sidecar: the ``reset`` sessions (a manual retry) start again from 0 attempts, unflagged; each of
    ``errors`` (session_id to reason, all failed at ``at``) gets one more attempt, and is flagged once it has failed
    more than ``MAX_AUTO_RETRIES`` times; the ``processed`` sessions are dropped. Writes nothing when that changes
    nothing."""
    processed, reset = set(processed), set(reset)
    if not errors and not processed and not reset:
        return
    current = read_runner_errors(cache_root)
    merged = {
        session_id: entry
        for session_id, entry in current.items()
        if session_id not in processed and session_id not in reset
    }
    for session_id, reason in errors.items():
        before = merged.get(session_id)
        attempts = (before.attempts if before is not None else 0) + 1
        merged[str(session_id)] = RunnerError(
            attempts=attempts, last=at, reason=str(reason)[:REASON_CHARS], flagged=attempts > MAX_AUTO_RETRIES
        )
    if merged == current:
        return
    data = json.dumps({key: merged[key].as_json() for key in sorted(merged)}, indent=1).encode("utf-8")
    store_for(cache_root).write(SIDECAR, data)


def held_back(recorded: Mapping[str, RunnerError], now: datetime.datetime) -> set[str]:
    """The sessions the automatic passes leave out at ``now``: flagged, or still in their back-off."""
    return {session_id for session_id, entry in recorded.items() if entry.held_at(now)}


def flagged(recorded: Mapping[str, RunnerError]) -> dict[str, RunnerError]:
    return {session_id: entry for session_id, entry in recorded.items() if entry.flagged}
